"""Exercise two real dashboard packages on a disposable loopback port."""

import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from tools.package_release import build_package

import ota_state as ota
from ota_release import ReleaseSource


class PackageSource(ReleaseSource):
    def __init__(self, version, archive, checksum):
        digest = checksum.read_text(encoding="ascii").split()[0]
        self.release = {"version": version, "digest": digest, "size": archive.stat().st_size}
        self.files = {path.name: path for path in (archive, checksum)}

    def _download(self, url, limit, **options):
        data = self.files[url.rsplit("/", 1)[-1]].read_bytes()
        if len(data) > limit:
            raise ValueError("Oversized fixture")
        return data


class PackagedOTAIntegrationTests(unittest.TestCase):
    def test_dashboard_packages_activate_and_roll_back_without_touching_usage(self):
        with tempfile.TemporaryDirectory(prefix="ota-integration-") as temporary:
            temp = Path(temporary).resolve()
            app = temp / "portable"
            app.mkdir()
            current, _ = build_package("v0.2.0", temp / "assets")
            next_package = PackageSource("v0.2.1", *build_package("v0.2.1", temp / "assets"))
            with ZipFile(current) as package:
                for name in package.namelist():
                    if name.startswith("overlay/"):
                        (app / Path(name).name).write_bytes(package.read(name))
            local_data = temp / "Local"
            roaming = temp / "Roaming"
            sentinels = {
                local_data / "AIUsageTracker" / "usage.db": b"monitor database fixture",
                roaming / "token-usage-widget" / "history.json": b'{"days": {}}',
                app / "widget-pos.json": b'{"x": 123, "y": 456}',
            }
            for path, value in sentinels.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            store = ota.UpdateStore(app)
            store.write_preferences({"autoCheck": False})
            with socket.socket() as test_socket:
                test_socket.bind(("127.0.0.1", 0))
                port = test_socket.getsockname()[1]
            nonce = secrets.token_urlsafe(32)
            identities = [("v0.2.0", nonce)]
            with patch.dict(os.environ, {
                "LOCALAPPDATA": str(local_data), "APPDATA": str(roaming),
                "AI_USAGE_TRACKER_HISTORY": str(roaming / "token-usage-widget" / "history.json"),
                "AI_USAGE_TRACKER_CCUSAGE": "", "AI_USAGE_TRACKER_CODEX_TIMEZONE": "",
            }):
                initial = ota._launch(store, store.runtime(), nonce, port)
                try:
                    self.assertTrue(ota._wait_for_dashboard(initial, port, "v0.2.0", nonce))
                    store.stage(next_package, next_package.release)
                    target, nonce = self.apply(store, port, identities, "v0.2.1", nonce)
                    self.assertEqual(store.runtime(), store.locate(target))
                    self.assertEqual(store.view()["previous"], "v0.2.0")
                    version, nonce = self.apply(store, port, identities, "v0.2.0", nonce, rollback=True)
                    self.assertEqual(version, "v0.2.0")
                    self.assertEqual(store.runtime(), app)
                    self.assertEqual(store.view()["previous"], target)
                    self.assertEqual({path: path.read_bytes() for path in sentinels}, sentinels)
                finally:
                    for version, secret in reversed(identities):
                        if ota._stopped(port, version, secret):
                            break
                    if initial.poll() is None:
                        initial.kill()
                        initial.wait(timeout=4)

    def apply(self, store, port, identities, version, nonce, *, rollback=False):
        token = store.begin(version, nonce, rollback=rollback)
        pending = store._read()["pending"]
        identities.extend(((pending["old"], pending["restore_nonce"]), (version, pending["trial_nonce"])))
        result = subprocess.run(
            [sys.executable, str(store.root / "ota_state.py"), "apply", token, str(port)],
            cwd=store.root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr or json.dumps(store.view(), ensure_ascii=False))
        self.assertTrue(ota._healthy(port, version, pending["trial_nonce"]))
        return version, pending["trial_nonce"]


if __name__ == "__main__":
    unittest.main()
