"""Update checks and the local controls for a managed dashboard instance."""

import hmac
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ota_release import IncompatibleRelease, RateLimited, ReleaseSource, version_key
from ota_state import UpdateStore


CHECK_INTERVAL = 24 * 60 * 60
BUSY_PHASES = {"checking", "downloading", "restarting"}


class UpdateController:
    def __init__(self, root, version, nonce, port, *, handoff=False, source=None, clock=time.time):
        self.root = Path(root)
        self.store = UpdateStore(self.root)
        self.version = version
        self.nonce = nonce
        self.port = port
        self.handoff = handoff
        self.origin = f"http://127.0.0.1:{port}"
        self.token = secrets.token_hex(32)
        self.source = ReleaseSource() if source is None else source
        self.clock = clock
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.prefs = {"autoCheck": True, "lastChecked": None, "lastAttempt": 0, "retryAt": 0}
        try:
            values = self.store.read_preferences()
            if isinstance(values, dict):
                if type(values.get("autoCheck")) is bool:
                    self.prefs["autoCheck"] = values["autoCheck"]
                if isinstance(values.get("lastChecked"), str):
                    self.prefs["lastChecked"] = values["lastChecked"]
                for key in ("lastAttempt", "retryAt"):
                    if type(values.get(key)) is int and values[key] >= 0:
                        self.prefs[key] = values[key]
        except (OSError, ValueError):
            pass
        self.release = None
        self.phase = "idle"
        self.error = ""

    def save_preferences(self):
        self.store.write_preferences(self.prefs)

    def start(self):
        threading.Thread(target=self.background, daemon=True).start()

    def stop(self):
        self.closed.set()

    def background(self):
        if self.closed.wait(5):
            return
        while not self.closed.is_set():
            self.check(automatic=True)
            self.closed.wait(60)

    def status(self):
        with self.lock:
            try:
                saved = self.store.view()
            except (OSError, ValueError):
                saved = {"phase": "error", "error": "本机更新状态无法读取。"}
            release = self.release or {}
            phase = self.phase
            if saved.get("phase") == "restarting" or phase == "restarting":
                phase = "restarting"
            elif phase == "idle" and saved.get("phase") in {"rolled-back", "error"}:
                phase = saved["phase"]
            return {
                "enabled": True,
                "token": self.token,
                "current": self.version,
                "previous": saved.get("previous"),
                "available": release.get("version"),
                "releaseUrl": release.get("url"),
                "notes": release.get("notes", ""),
                "installable": bool(release) and release.get("installable", True),
                "autoCheck": self.prefs["autoCheck"],
                "lastChecked": self.prefs["lastChecked"],
                "phase": phase,
                "error": self.error or saved.get("error", ""),
            }

    def busy(self):
        try:
            return self.phase in BUSY_PHASES or self.store.view().get("phase") == "restarting"
        except (OSError, ValueError):
            return True

    def check(self, automatic=False):
        with self.lock:
            now = int(self.clock())
            last_attempt = self.prefs["lastAttempt"]
            if self.busy() or (automatic and (not self.prefs["autoCheck"] or last_attempt and now < last_attempt + CHECK_INTERVAL)):
                return False
            if now < self.prefs["retryAt"] or (not automatic and last_attempt and now < last_attempt + 10):
                return False
            self.prefs["lastAttempt"] = now
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.prefs["lastAttempt"] = last_attempt
                self.phase, self.error = "error", "无法保存更新检查状态。"
                return False
            self.phase, self.error = "checking", ""
            threading.Thread(target=self.fetch_release, daemon=True).start()
            return True

    def fetch_release(self):
        release, error, retry = None, "", 0
        try:
            release = self.source.latest()
            if release and version_key(release["version"]) <= version_key(self.version):
                release = None
        except IncompatibleRelease as exc:
            if exc.version and version_key(exc.version) > version_key(self.version):
                release = {"version": exc.version, "url": exc.url, "notes": exc.notes, "installable": False}
            elif not exc.version:
                error = "当前发布包需要手动安装。"
        except RateLimited as exc:
            retry = int(self.clock()) + exc.retry_after
            error = "GitHub 暂时限制了更新检查，请稍后重试。"
        except (ValueError, OSError, KeyError):
            error = "暂时无法检查更新，请确认网络后重试。"
        with self.lock:
            if not error:
                self.release = release
            self.phase, self.error = ("error" if error else "idle"), error
            self.prefs["lastChecked"] = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
            self.prefs["retryAt"] = retry
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.phase, self.error = "error", "无法保存更新检查状态。"

    def set_auto_check(self, enabled):
        with self.lock:
            old = self.prefs["autoCheck"]
            self.prefs["autoCheck"] = enabled
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.prefs["autoCheck"] = old
                self.phase, self.error = "error", "无法保存自动检查设置。"
                return False
            return True

    def apply(self, version=None, *, rollback=False):
        with self.lock:
            if self.busy():
                return False
            release = self.release
            if rollback:
                version = self.store.view().get("previous")
                if not version or version == self.version:
                    return False
            elif not release or version != release["version"] or not release.get("installable", True):
                return False
            self.phase, self.error = "downloading", ""
            threading.Thread(target=self.prepare, args=(version, release, rollback), daemon=True).start()
            return True

    def prepare(self, version, release, rollback):
        transaction = None
        try:
            if not rollback:
                self.store.stage(self.source, release)
            transaction = self.store.begin(version, self.nonce, rollback=rollback)
            # The helper is the only process that may commit or roll back the transition.
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
            subprocess.Popen(
                [sys.executable, str(self.root / "ota_state.py"), "apply", transaction, str(self.port)],
                cwd=self.root, creationflags=flags, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            )
            with self.lock:
                # The journal is authoritative after handing off to the worker. If
                # it aborts before stopping this process, its error remains visible.
                self.phase = "idle"
        except (ValueError, OSError, RuntimeError) as exc:
            if transaction is not None:
                try:
                    self.store.abort(transaction, "无法启动升级进程，当前版本继续运行。")
                except (ValueError, OSError, RuntimeError):
                    pass
            with self.lock:
                if isinstance(exc, IncompatibleRelease) and self.release:
                    self.release = {**self.release, "installable": False}
                    self.error = "此版本需要手动安装。"
                else:
                    self.error = "下载、校验或启动升级失败，当前版本继续运行。"
                self.phase = "error"

    def matches_host(self, handler):
        return handler.client_address[0] == "127.0.0.1" and handler.headers.get("Host") == f"127.0.0.1:{self.port}"

    def matches_origin(self, handler):
        return self.matches_host(handler) and handler.headers.get("Origin") == self.origin

    def action_allowed(self, handler):
        return self.matches_origin(handler) and hmac.compare_digest(handler.headers.get("X-Update-Token", "").encode("utf-8"), self.token.encode("ascii"))

    def internal_allowed(self, handler):
        return (self.matches_host(handler) and not handler.headers.get("Origin") and
                hmac.compare_digest(handler.headers.get("X-Update-Instance", "").encode("utf-8"), self.nonce.encode("ascii")))

    def health(self, handler):
        challenge = handler.headers.get("X-Update-Challenge", "")
        if (not self.matches_host(handler) or handler.headers.get("Origin") or
                not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", challenge)):
            return None
        proof = hmac.digest(self.nonce.encode("ascii"), f"{self.version}:{challenge}".encode("ascii"), "sha256")
        return {"version": self.version, "proof": proof.hex()}
