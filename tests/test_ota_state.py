from hashlib import sha256
import json
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))

import ota_state as ota
from ota_release import RUNTIME_REQUIRED


SERVER = """\
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
from pathlib import Path
import threading

p = argparse.ArgumentParser()
p.add_argument("--managed-root")
p.add_argument("--managed-nonce")
p.add_argument("--managed-port", type=int)
p.add_argument("--managed-handoff", action="store_true")
args = p.parse_args()
version = json.loads(Path(__file__).with_name("ota_manifest.json").read_text())["version"]

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def authorize(self, path):
        if self.path == path and self.headers.get("X-Update-Instance") == args.managed_nonce:
            return True
        self.send_error(403)
        return False

    def do_GET(self):
        challenge = self.headers.get("X-Update-Challenge")
        if self.path == "/updates/internal/health" and challenge and not self.headers.get("X-Update-Instance"):
            proof = hmac.digest(args.managed_nonce.encode(), f"{version}:{challenge}".encode(), "sha256").hex()
            body = json.dumps({"version": version, "proof": proof}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(403)

    def do_POST(self):
        if self.authorize("/updates/internal/stop"):
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            threading.Thread(target=self.server.shutdown, daemon=True).start()

with ThreadingHTTPServer(("127.0.0.1", args.managed_port), Handler) as app:
    app.serve_forever(poll_interval=0.05)
"""


def write_package(directory, version, script=SERVER):
    files = {}
    for name in RUNTIME_REQUIRED:
        content = script.encode() if name == "dashboard.py" else b"fixture"
        (directory / name).write_bytes(content)
        files[name] = sha256(content).hexdigest()
    manifest = dict(schema=1, version=version, platform="windows-x64", bootstrap_api=1, files=files)
    (directory / "ota_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


class FixtureSource:
    def __init__(self, script=SERVER):
        self.script = script

    def stage(self, release, directory):
        write_package(directory, release["version"], self.script)


class UpdateStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        write_package(self.root, "v0.2.0")
        self.store = ota.UpdateStore(self.root)
        self.identities = []
        self.children = []
        original_launch = ota._launch

        def capture_child(*args, **kwargs):
            child = original_launch(*args, **kwargs)
            self.children.append(child)
            return child

        launches = patch.object(ota, "_launch", side_effect=capture_child)
        launches.start()
        self.addCleanup(launches.stop)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.addCleanup(self.stop_fixtures)

    def stop_fixtures(self):
        if ota._listening(self.port):
            for version, nonce in reversed(self.identities):
                if ota._stopped(self.port, version, nonce):
                    break
        for child in self.children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=2)

    def stage(self, version="v0.2.1", script=SERVER):
        return self.store.stage(FixtureSource(script), {"version": version})

    def start(self, version, nonce=None):
        nonce = nonce or secrets.token_urlsafe(32)
        self.identities.append((version, nonce))
        process = ota._launch(self.store, self.store.locate(version), nonce, self.port)
        self.assertTrue(ota._wait_for_dashboard(process, self.port, version, nonce),
                        f"Test dashboard {version} did not bind its port (exit={process.poll()})")
        return nonce

    def begin(self, version, old_nonce, **kwargs):
        token = self.store.begin(version, old_nonce, **kwargs)
        pending = self.store._read()["pending"]
        self.identities.extend(((version, pending["trial_nonce"]), (pending["old"], pending["restore_nonce"])))
        return token, pending

    def test_installs_previous_slot_and_explicitly_rolls_back(self):
        sentinel = self.root / "widget-pos.json"
        sentinel.write_bytes(b"local data")
        old_nonce = self.start("v0.2.0")
        version = self.stage()
        token, pending = self.begin(version, old_nonce)
        self.assertEqual(self.store.runtime(), self.root)
        self.assertTrue(ota.run_worker(self.root, token, port=self.port))
        self.assertTrue(ota._healthy(self.port, version, pending["trial_nonce"]))
        self.assertEqual(self.store.view()["previous"], "v0.2.0")
        self.assertEqual(self.store.runtime(), self.store.locate(version))
        self.assertEqual(sentinel.read_bytes(), b"local data")

        token, pending = self.begin("v0.2.0", pending["trial_nonce"], rollback=True)
        self.assertTrue(ota.run_worker(self.root, token, port=self.port))
        self.assertTrue(ota._healthy(self.port, "v0.2.0", pending["trial_nonce"]))
        self.assertEqual(self.store.view()["previous"], version)

    def test_failed_start_restores_previous_service(self):
        old_nonce = self.start("v0.2.0")
        version = self.stage(script="raise SystemExit(7)")
        token, pending = self.begin(version, old_nonce)
        self.assertFalse(ota.run_worker(self.root, token, port=self.port))
        self.assertTrue(ota._healthy(self.port, "v0.2.0", pending["restore_nonce"]))
        self.assertEqual(self.store.view()["phase"], "rolled-back")
        self.assertEqual(self.store.view()["failed"], version)
        self.assertEqual(self.store.runtime(), self.root)

    def test_recovery_stops_only_authenticated_interrupted_trial(self):
        version = self.stage()
        token, pending = self.begin(version, secrets.token_urlsafe(32))
        self.assertFalse(ota.recover(self.store, port=self.port))
        with self.store.lock():
            state = self.store._read()
            state["pending"]["started"] = True
            self.store._write(state)
        wrong_nonce = self.start(version, "-" + "a" * 42)
        self.assertFalse(ota.recover(self.store, port=self.port))
        self.assertTrue(ota._healthy(self.port, version, wrong_nonce))
        self.assertTrue(ota._stopped(self.port, version, wrong_nonce))
        # This is an intentionally different fixture process. Wait for its Windows
        # socket cleanup before starting the authenticated trial on the same port.
        self.children[-1].wait(timeout=5)

        self.start(version, pending["trial_nonce"])
        self.assertTrue(ota.recover(self.store, port=self.port))
        self.assertFalse(ota._listening(self.port))
        self.assertEqual(self.store.runtime(), self.root)
        self.assertEqual(self.store.view()["phase"], "rolled-back")
        self.assertFalse(self.store.abort(token, "n/a"))

    def test_rejects_busy_and_corrupt_slots_and_preserves_active(self):
        version = self.stage()
        (self.store.locate(version) / "dashboard.py").write_bytes(b"wrong")
        with self.assertRaises(ValueError):
            self.begin(version, secrets.token_urlsafe(32))
        self.assertEqual(self.store.runtime(), self.root)
        with self.store.lock():
            self.assertFalse(ota.recover(self.store, port=self.port))
            self.assertEqual(self.store.read_preferences(), {})
            self.store.write_preferences({"autoCheck": False})
            self.assertEqual(self.store.read_preferences(), {"autoCheck": False})
        with self.assertRaises(ValueError):
            self.stage("v0.2.0")

    def test_unknown_listener_never_receives_stop_or_secret(self):
        with patch.object(ota, "_listening", return_value=True), patch.object(
            ota, "_request", return_value={"version": "v0.2.0", "proof": "fake"},
        ) as request:
            nonce = secrets.token_urlsafe(32)
            self.assertFalse(ota._stopped(self.port, "v0.2.0", nonce))
        request.assert_called_once()
        _, operation, headers = request.call_args.args
        self.assertEqual(operation, "health")
        self.assertEqual(set(headers), {"X-Update-Challenge"})
        self.assertNotIn(nonce, headers.values())


if __name__ == "__main__":
    unittest.main()
