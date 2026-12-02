import errno
import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
from dashboard import Handler, bind_dashboard
from ota_controller import CHECK_INTERVAL, UpdateController
from ota_release import RUNTIME_REQUIRED, IncompatibleRelease, RateLimited


class UpdateApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        manifest = {
            "schema": 1, "version": "v0.2.0", "platform": "windows-x64", "bootstrap_api": 1,
            "files": dict.fromkeys(RUNTIME_REQUIRED, hashlib.sha256(b"unused").hexdigest()),
        }
        (self.root / "ota_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.source = Mock()
        self.source.latest.return_value = None
        self.clock = Mock(return_value=1_800_000_000)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.controller = self.new_controller()
        self.server.updates = self.controller
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.worker.start()
        self.addCleanup(self.finish_server)

    def new_controller(self):
        return UpdateController(self.root, "v0.2.0", "a" * 32, self.port, source=self.source, clock=self.clock)

    def finish_server(self):
        self.controller.stop()
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=2)

    def request(self, path="/updates/status", *, method="GET", data=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, path, body=None if data is None else json.dumps(data), headers=headers or {})
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def post(self, action, data=None, **override):
        headers = {
            "Origin": self.controller.origin, "Content-Type": "application/json", "X-Update-Token": self.controller.token,
            **override,
        }
        return self.request("/updates/" + action, method="POST", data={} if data is None else data, headers=headers)

    def wait_result(self):
        for _ in range(200):
            result = self.request()[1]
            if result["phase"] != "checking":
                return result
            time.sleep(.01)
        self.fail("Update check did not complete")

    def test_application_post_requires_expected_host_origin_and_token(self):
        self.assertEqual(self.request(headers={"Host": "foreign.example"})[0], 403)
        self.assertEqual(self.request(headers={"Origin": "https://foreign.example"})[0], 403)
        for header in ({"Origin": "https://foreign.example"}, {"Origin": ""}, {"Host": "foreign.example"},
                       {"X-Update-Token": "foreign"}):
            self.assertEqual(self.post("check", **header)[0], 403)
        self.assertEqual(self.post("check", {"extra": True})[0], 400)
        self.assertEqual(self.post("settings", {"autoCheck": "false"})[0], 400)
        self.assertEqual(self.request("/updates/install")[0], 404)
        self.assertEqual(self.request("/updates/internal/health")[0], 403)
        self.assertEqual(self.request("/updates/internal/stop", method="POST")[0], 403)
        self.source.latest.assert_not_called()

    def test_standalone_dashboard_disables_updates(self):
        self.server.updates = None
        self.assertEqual(self.request(), (200, {"enabled": False}))
        self.assertEqual(self.post("check")[0], 404)

    def test_preferences_persist_and_automatic_checks_are_daily(self):
        self.assertEqual(self.post("settings", {"autoCheck": False})[0], 202)
        self.assertFalse(self.new_controller().status()["autoCheck"])
        self.assertFalse(self.controller.check(automatic=True))
        self.assertEqual(self.post("settings", {"autoCheck": True})[0], 202)
        first = self.clock.return_value
        self.assertTrue(self.controller.check(automatic=True))
        self.assertIsNotNone(self.wait_result()["lastChecked"])
        self.clock.return_value = first + CHECK_INTERVAL - 1
        self.assertFalse(self.new_controller().check(automatic=True))
        self.clock.return_value += 1
        self.assertTrue(self.controller.check(automatic=True))
        self.wait_result()
        self.assertEqual(self.source.latest.call_count, 2)

    def test_rate_limit_and_incompatible_release_are_safe_for_manual_check(self):
        self.source.latest.side_effect = RateLimited(60)
        self.assertEqual(self.post("check")[0], 202)
        self.assertEqual(self.wait_result()["phase"], "error")
        self.clock.return_value += 30
        self.assertEqual(self.post("check")[0], 409)
        self.clock.return_value += 31
        self.source.latest.side_effect = IncompatibleRelease("v0.3.0", "publication notes")
        self.assertEqual(self.post("check")[0], 202)
        result = self.wait_result()
        self.assertEqual(result["available"], "v0.3.0")
        self.assertFalse(result["installable"])
        self.assertEqual(self.post("install", {"version": "v0.3.0"})[0], 409)
        self.source.stage.assert_not_called()

    def test_install_requires_discovered_version_and_is_single_flight(self):
        self.source.latest.return_value = {"version": "v0.2.1", "notes": "next"}
        self.assertEqual(self.post("install", {"version": "v0.2.1"})[0], 409)
        self.assertEqual(self.post("check")[0], 202)
        self.assertEqual(self.wait_result()["available"], "v0.2.1")
        self.assertEqual(self.post("install", {"version": "v0.3.0"})[0], 409)
        entered = threading.Event()
        self.controller.prepare = Mock(side_effect=lambda *args: entered.set())
        self.assertEqual(self.post("install", {"version": "v0.2.1"})[0], 202)
        self.assertTrue(entered.wait(2))
        self.assertEqual(self.post("install", {"version": "v0.2.1"})[0], 409)
        self.controller.prepare.assert_called_once()


class DashboardBindingTests(unittest.TestCase):
    def test_retries_busy_port_only_during_handoff(self):
        busy = OSError(errno.EADDRINUSE, "Socket is in use")
        server = object()
        with patch("dashboard.ThreadingHTTPServer", side_effect=[busy, server]) as bind, patch("dashboard.time.sleep"):
            self.assertIs(bind_dashboard(12345, handoff=True), server)
            self.assertEqual(bind.call_count, 2)
        with patch("dashboard.ThreadingHTTPServer", side_effect=busy) as bind:
            with self.assertRaises(OSError):
                bind_dashboard(12345, handoff=False)
            bind.assert_called_once()


if __name__ == "__main__":
    unittest.main()
