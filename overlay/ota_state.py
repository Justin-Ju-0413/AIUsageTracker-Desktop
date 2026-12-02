"""Versioned dashboard slots and the detached activation worker."""

import contextlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ota_release import read_manifest, verify_runtime, version_key


LOCK_GRACE = 15
START_TIMEOUT = 12
STOP_TIMEOUT = 6
NONCE = re.compile(r"[A-Za-z0-9_-]{24,128}\Z")
PROOF = re.compile(r"[0-9a-f]{64}\Z")


class UpdateError(ValueError):
    pass


class UpdateBusy(UpdateError):
    pass


def _ordinary(path, *, directory=False, create=False):
    if create:
        path.mkdir(exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    correct_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not correct_type(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise UpdateError(f"更新路径不是普通{'目录' if directory else '文件'}：{path.name}")
    return True


def _atomic_json(path, content):
    _ordinary(path)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(content, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.025 * (attempt + 1))
    finally:
        temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def _file_lock(path, wait):
    _ordinary(path)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            acquire = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            acquire = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        deadline = time.monotonic() + wait
        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise UpdateBusy("已有更新操作正在进行") from exc
                time.sleep(0.05)
        try:
            yield
        finally:
            unlock()


class UpdateStore:
    def __init__(self, root: Path):
        self.root = root.resolve(strict=True)
        self.base = read_manifest(self.root / "ota_manifest.json")["version"]
        self.private = self.root / ".updates"
        self.versions = self.private / "versions"
        self.state = self.private / "state.json"
        self.preferences = self.private / "preferences.json"

    @contextlib.contextmanager
    def lock(self, *, wait=0):
        _ordinary(self.private, directory=True, create=True)
        _ordinary(self.versions, directory=True, create=True)
        with _file_lock(self.private / "apply.lock", wait):
            yield

    def _read(self):
        if not _ordinary(self.private, directory=True) or not _ordinary(self.state):
            return {"active": self.base}
        with self.state.open(encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict) or not isinstance(state.get("active"), str):
            raise UpdateError("更新指针格式无效")
        for name in ("active", "previous", "failed", "bootstrap"):
            if state.get(name) is not None:
                version_key(state[name])
        pending = state.get("pending")
        if pending is not None:
            if not isinstance(pending, dict):
                raise UpdateError("更新事务格式无效")
            for name in ("token", "old_nonce", "trial_nonce", "restore_nonce"):
                if not isinstance(pending.get(name), str) or not NONCE.fullmatch(pending[name]):
                    raise UpdateError("更新事务身份无效")
            for name in ("old", "target"):
                version_key(pending.get(name))
            if (type(pending.get("reserved_at")) not in (int, float)
                    or type(pending.get("started")) is not bool):
                raise UpdateError("更新事务状态无效")
        return state

    def _write(self, state):
        _atomic_json(self.state, state)

    def read_preferences(self):
        if not _ordinary(self.private, directory=True) or not _ordinary(self.preferences):
            return {}
        with self.preferences.open(encoding="utf-8") as stream:
            values = json.load(stream)
        if not isinstance(values, dict):
            raise UpdateError("更新偏好格式无效")
        return values

    def write_preferences(self, values):
        _ordinary(self.private, directory=True, create=True)
        _atomic_json(self.preferences, values)

    def _current(self, state):
        if state.get("bootstrap", self.base) != self.base and not state.get("pending"):
            # A newer package may be copied into the portable root manually.
            active = state.get("active", self.base)
            if version_key(self.base) > version_key(active):
                return self.base
        return state.get("active", self.base)

    def locate(self, version):
        version_key(version)
        if version == self.base:
            return self.root
        if not _ordinary(self.private, directory=True) or not _ordinary(self.versions, directory=True):
            raise UpdateError("找不到已安装的面板版本")
        path = self.versions / version
        if not _ordinary(path, directory=True):
            raise UpdateError("找不到已安装的面板版本")
        return path

    def _verified_slot(self, version):
        path = self.locate(version)
        if verify_runtime(path)["version"] != version:
            raise UpdateError("面板目录版本与更新指针不符")
        return path

    def runtime(self):
        return self._verified_slot(self._current(self._read()))

    def view(self):
        state = self._read()
        current = self._current(state)
        previous = state.get("previous")
        if current != state.get("active", self.base):
            previous = state.get("active")
        if previous == current:
            previous = None
        if previous:
            try:
                self.locate(previous)
            except UpdateError:
                previous = None
        return {
            "current": current,
            "previous": previous,
            "error": state.get("error"),
            "phase": "restarting" if state.get("pending") else state.get("phase", "idle"),
            "failed": state.get("failed"),
        }

    def stage(self, source, release):
        version = release["version"]
        version_key(version)
        with self.lock():
            if version_key(version) <= version_key(self._current(self._read())):
                raise UpdateError("更新版本须高于当前版本")
        with tempfile.TemporaryDirectory(prefix=".download-", dir=self.versions) as temporary:
            slot = Path(temporary)
            source.stage(release, slot)
            candidate = verify_runtime(slot)
            if candidate["version"] != version:
                raise UpdateError("更新包与所选发布版本不符")
            with self.lock():
                state = self._read()
                if state.get("pending") or version_key(version) <= version_key(self._current(state)):
                    raise UpdateBusy("另一项更新已先完成准备")
                final = self.versions / version
                if _ordinary(final, directory=True):
                    if verify_runtime(final) != candidate:
                        raise UpdateError("该版本的已验证文件与此次发布内容不同")
                else:
                    os.replace(slot, final)
        return version

    def begin(self, version, old_nonce, *, rollback=False):
        if not isinstance(old_nonce, str) or not NONCE.fullmatch(old_nonce):
            raise UpdateError("当前面板身份无效")
        with self.lock():
            state = self._read()
            if state.get("pending"):
                raise UpdateBusy("已有更新操作正在进行")
            current = self._current(state)
            if rollback:
                if version != self.view()["previous"]:
                    raise UpdateError("找不到可回退的上一版")
            elif version_key(version) <= version_key(current):
                raise UpdateError("更新版本须高于当前版本")
            self._verified_slot(current)
            self._verified_slot(version)
            token = secrets.token_urlsafe(32)
            pending = {
                "token": token, "old": current, "target": version, "old_nonce": old_nonce,
                "trial_nonce": secrets.token_urlsafe(32), "restore_nonce": secrets.token_urlsafe(32),
                "reserved_at": time.time(), "started": False,
            }
            state.update(active=current, bootstrap=self.base, pending=pending, error=None)
            self._write(state)
            return token

    def abort(self, token, reason):
        with self.lock():
            state = self._read()
            pending = state.get("pending")
            if not pending or pending["token"] != token or pending["started"]:
                return False
            state.update(pending=None, phase="error", error=str(reason))
            self._write(state)
            return True


def dashboard_command(root, runtime, nonce, *, port=8765, handoff=False):
    command = [
        sys.executable, str(runtime / "dashboard.py"), "--managed-root", str(root),
        f"--managed-nonce={nonce}", "--managed-port", str(port),
    ]
    if handoff:
        command.append("--managed-handoff")
    return command


def _request(port, operation, headers):
    method = "GET" if operation == "health" else "POST"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        conn.request(method, f"/updates/internal/{operation}", headers=headers)
        response = conn.getresponse()
        if operation == "stop":
            return response.status in (200, 202)
        if response.status == 200:
            data = response.read(4097)
            if len(data) <= 4096:
                return json.loads(data)
    except (OSError, http.client.HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return None


def _healthy(port, version, nonce):
    challenge = secrets.token_urlsafe(32)
    result = _request(port, "health", {"X-Update-Challenge": challenge})
    if not isinstance(result, dict) or result.get("version") != version:
        return False
    proof = result.get("proof")
    if not isinstance(proof, str) or not PROOF.fullmatch(proof):
        return False
    expected = hmac.digest(nonce.encode("ascii"), f"{version}:{challenge}".encode("ascii"), "sha256").hex()
    return hmac.compare_digest(expected, proof)


def _listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _wait_for(test, timeout):
    deadline = time.monotonic() + timeout
    while True:
        if test():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _stopped(port, version, nonce):
    if not _listening(port):
        return True
    if not _healthy(port, version, nonce) or not _request(port, "stop", {"X-Update-Instance": nonce}):
        return not _listening(port)
    return _wait_for(lambda: not _listening(port), STOP_TIMEOUT)


def _launch(store, slot, nonce, port):
    command = dashboard_command(store.root, slot, nonce, port=port, handoff=True)
    flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    return subprocess.Popen(
        command, cwd=store.root, creationflags=flags, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _wait_for_dashboard(process, port, version, nonce):
    ready = False

    def finished():
        nonlocal ready
        ready = _healthy(port, version, nonce)
        return ready or process.poll() is not None

    _wait_for(finished, START_TIMEOUT)
    return ready


def _discard_trial(process, port, version, nonce):
    if process is not None:
        _stopped(port, version, nonce)
        if process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()  # Only the exact child created by this worker.
                process.wait(timeout=2)


def _restore(store, pending, port):
    old = pending["old"]
    old_nonce, restore_nonce = pending["old_nonce"], pending["restore_nonce"]
    if _healthy(port, old, old_nonce) or _healthy(port, old, restore_nonce):
        return True
    if not _stopped(port, pending["target"], pending["trial_nonce"]):
        return False
    child = _launch(store, store._verified_slot(old), restore_nonce, port)
    return _wait_for_dashboard(child, port, old, restore_nonce)


def _rollback_state(store, state, pending, reason, restored):
    state.update(
        active=pending["old"], failed=pending["target"], pending=None if restored else pending,
        phase="rolled-back" if restored else "error", error=str(reason)[:360],
    )
    store._write(state)


def run_worker(root, token, *, port=8765):
    store = UpdateStore(root)
    with store.lock(wait=4):
        state = store._read()
        pending = state.get("pending")
        if not pending or pending["token"] != token or pending["started"]:
            return False
        pending["started"] = True
        store._write(state)
        child = None
        target = pending["target"]
        try:
            runtime = store._verified_slot(target)
            if not _stopped(port, pending["old"], pending["old_nonce"]):
                raise UpdateError("无法安全关闭当前的面板服务")
            child = _launch(store, runtime, pending["trial_nonce"], port)
            if not _wait_for_dashboard(child, port, target, pending["trial_nonce"]):
                raise UpdateError("新版面板未通过启动验证")
            store._write({
                **state, "active": target, "previous": pending["old"],
                "pending": None, "phase": "idle", "error": None, "failed": None,
            })
            return True
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            try:
                _discard_trial(child, port, target, pending["trial_nonce"])
                restored = _restore(store, pending, port)
            except (OSError, ValueError, subprocess.SubprocessError):
                restored = False
            _rollback_state(store, state, pending, error, restored)
            return False


def recover(store, port=8765):
    """Allow ordinary launcher startup only after any interrupted handoff is safe."""
    try:
        with store.lock():
            state = store._read()
            pending = state.get("pending")
            if not pending:
                return True
            if not pending["started"] and 0 <= time.time() - pending["reserved_at"] < LOCK_GRACE:
                return False
            old = pending["old"]
            if _healthy(port, old, pending["old_nonce"]) or _healthy(port, old, pending["restore_nonce"]):
                restored = True
            else:
                restored = _stopped(port, pending["target"], pending["trial_nonce"])
            _rollback_state(store, state, pending, "上次更新中断，已选回上一可用版本" if restored else
                            "更新中断，无法确认本机面板身份", restored)
            return restored
    except UpdateBusy:
        return False


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "apply" or not NONCE.fullmatch(sys.argv[2]):
        sys.exit(2)
    sys.exit(0 if run_worker(Path(__file__).resolve().parent, sys.argv[2], port=int(sys.argv[3])) else 1)
