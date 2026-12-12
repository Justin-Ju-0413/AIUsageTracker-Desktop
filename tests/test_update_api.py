import errno
import hashlib
import json
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
from dashboard import CHECK_CACHE_SECONDS, CHECK_INTERVAL, Handler, UpdateController, bind_dashboard
from ota_release import RUNTIME_REQUIRED, IncompatibleRelease, RateLimited, ReleaseError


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

    def new_controller(self, version="v0.2.0"):
        return UpdateController(self.root, version, "a" * 32, self.port, source=self.source, clock=self.clock)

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

    def test_rejected_post_with_separately_sent_body_returns_json_without_parsing(self):
        client = HTTPConnection("127.0.0.1", self.port, timeout=3)
        self.addCleanup(client.close)
        with patch.object(Handler, "action_payload", side_effect=AssertionError("parsed a rejected request")):
            client.putrequest("POST", "/updates/check")
            client.putheader("Content-Type", "application/json")
            client.putheader("Content-Length", "2")
            client.endheaders()
            time.sleep(.025)
            client.send(b"{}")
            response = client.getresponse()
            self.assertEqual(response.status, 403)
            self.assertIn("error", json.load(response))
        self.source.latest.assert_not_called()

    def test_preferences_persist_and_automatic_checks_are_daily(self):
        self.assertIsNone(self.request()[1]["checkOutcome"])
        self.assertEqual(self.post("settings", {"autoCheck": False})[0], 202)
        self.assertFalse(self.new_controller().status()["autoCheck"])
        self.assertFalse(self.controller.check(automatic=True))
        self.assertEqual(self.post("settings", {"autoCheck": True})[0], 202)
        first = self.clock.return_value
        self.assertTrue(self.controller.check(automatic=True))
        result = self.wait_result()
        self.assertIsNotNone(result["lastChecked"])
        self.assertEqual(result["checkOutcome"], "current")
        self.assertEqual(result["retryAt"], 0)
        self.clock.return_value = first + CHECK_INTERVAL - 1
        self.assertFalse(self.new_controller().check(automatic=True))
        self.clock.return_value += 1
        self.assertTrue(self.controller.check(automatic=True))
        self.wait_result()
        self.assertEqual(self.source.latest.call_count, 2)

    def test_rate_limit_and_incompatible_release_are_safe_for_manual_check(self):
        self.source.latest.side_effect = RateLimited(60)
        self.assertEqual(self.post("check")[0], 202)
        result = self.wait_result()
        self.assertEqual(result["phase"], "error")
        self.assertEqual(result["checkOutcome"], "rate-limited")
        self.assertEqual(result["retryAt"], self.clock.return_value + 60)
        self.clock.return_value += 30
        self.assertEqual(self.post("check")[0], 409)
        restarted = self.new_controller()
        self.assertFalse(restarted.check())
        self.assertEqual(restarted.status()["error"], result["error"])
        self.assertEqual(restarted.status()["lastChecked"], result["lastChecked"])
        self.clock.return_value += 31
        self.assertEqual(restarted.status()["retryAt"], 0)
        self.assertEqual(restarted.status()["checkOutcome"], "rate-limited")
        self.source.latest.side_effect = IncompatibleRelease("v0.3.0", "publication notes")
        self.assertEqual(self.post("check")[0], 202)
        result = self.wait_result()
        self.assertEqual(result["available"], "v0.3.0")
        self.assertEqual(result["checkOutcome"], "manual-install")
        self.assertEqual(result["retryAt"], 0)
        self.assertFalse(result["installable"])
        self.assertEqual(self.post("install", {"version": "v0.3.0"})[0], 409)
        self.source.stage.assert_not_called()

    def test_discovers_release_without_persisting_installer_information(self):
        self.source.latest.return_value = {
            "version": "v0.2.1", "url": "https://github.com/releases/tag/v0.2.1", "notes": "Release notes",
        }
        self.assertEqual(self.post("check")[0], 202)
        before = self.wait_result()
        self.assertEqual(before["checkOutcome"], "available")
        self.assertEqual(before["available"], "v0.2.1")
        preferences = self.controller.store.read_preferences()
        self.assertEqual(preferences["checkOutcome"], "available")
        self.assertTrue({"available", "releaseUrl", "notes", "url", "digest"}.isdisjoint(preferences))
        after = self.new_controller().status()
        self.assertEqual(after["checkOutcome"], "available")
        self.assertEqual(after["lastChecked"], before["lastChecked"])
        self.assertIsNone(after["available"])
        self.assertIsNone(after["releaseUrl"])
        self.assertFalse(after["installable"])

    def test_recent_success_is_cached_across_restart_and_kept_on_rate_limit(self):
        now = self.clock.return_value
        self.assertEqual(self.post("check")[0], 202)
        first = self.wait_result()
        self.assertEqual(first["lastSuccessfulCheck"], first["lastChecked"])
        self.assertFalse(first["checkCached"])
        self.clock.return_value = now + 11
        self.controller = self.new_controller()
        self.server.updates = self.controller
        self.assertEqual(self.post("check")[0], 202)
        cached = self.wait_result()
        self.assertTrue(cached["checkCached"])
        self.assertEqual(cached["lastChecked"], first["lastChecked"])
        self.source.latest.assert_called_once_with()

        self.clock.return_value = now + CHECK_CACHE_SECONDS
        self.source.latest.side_effect = RateLimited(60)
        self.assertEqual(self.post("check")[0], 202)
        failed = self.wait_result()
        self.assertEqual(failed["checkOutcome"], "rate-limited")
        self.assertFalse(failed["checkCached"])
        self.assertNotEqual(failed["lastChecked"], first["lastChecked"])
        self.assertEqual(failed["lastSuccessfulCheck"], first["lastChecked"])
        self.assertEqual(self.new_controller().status()["lastSuccessfulCheck"], first["lastChecked"])
        self.assertEqual(self.source.latest.call_count, 2)

    def test_last_completed_network_outcome_survives_restart_and_in_flight_check(self):
        self.source.latest.side_effect = OSError("Offline")
        self.assertEqual(self.post("check")[0], 202)
        before = self.wait_result()
        self.assertEqual(before["checkOutcome"], "network-error")
        self.assertEqual(before["phase"], "error")
        restarted = self.new_controller()
        self.assertEqual(restarted.status()["error"], before["error"])
        self.assertEqual(restarted.status()["phase"], "error")
        with patch.object(restarted.store, "view", return_value={"phase": "rolled-back", "error": "Rollback details"}):
            state = restarted.status()
            self.assertEqual(state["phase"], "rolled-back")
            self.assertEqual(state["error"], "Rollback details")
            self.assertEqual(state["checkOutcome"], "network-error")

        self.clock.return_value += 11
        complete = threading.Event()
        self.addCleanup(complete.set)

        def wait_for_completion():
            complete.wait(timeout=2)
            return None

        self.source.latest.side_effect = wait_for_completion
        self.assertEqual(self.post("check")[0], 202)
        checking = self.request()[1]
        self.assertEqual(checking["phase"], "checking")
        self.assertEqual(checking["lastChecked"], before["lastChecked"])
        self.assertEqual(checking["checkOutcome"], "network-error")
        complete.set()
        after = self.wait_result()
        self.assertEqual(after["checkOutcome"], "current")
        self.assertNotEqual(after["lastChecked"], before["lastChecked"])
        self.assertEqual(after["error"], "")

    def test_legacy_cooldown_and_invalid_saved_outcomes(self):
        self.controller.store.write_preferences({"retryAt": self.clock.return_value - 1})
        legacy = self.new_controller().status()
        self.assertEqual(legacy["checkOutcome"], "rate-limited")
        self.assertEqual(legacy["retryAt"], 0)
        self.assertEqual(legacy["phase"], "error")
        self.assertIn("GitHub", legacy["error"])
        for invalid in (["current"], False, "unknown-outcome"):
            self.controller.store.write_preferences({
                "checkOutcome": invalid, "checkedVersion": "v0.2.0", "retryAt": True,
            })
            state = self.new_controller().status()
            self.assertIsNone(state["checkOutcome"])
            self.assertEqual(state["retryAt"], 0)

    def test_temporary_failures_retry_twice_then_return_to_daily_schedule(self):
        self.source.latest.side_effect = TimeoutError("private detail")
        for interval in (900, 3600, CHECK_INTERVAL, CHECK_INTERVAL):
            now = self.clock.return_value
            self.assertTrue(self.controller.check(automatic=True))
            failure = self.wait_result()
            self.assertEqual(failure["checkReason"], "timeout")
            self.assertEqual(failure["retryAt"], now + 10)
            self.assertEqual(failure["nextAutoAt"], now + interval)
            self.assertNotIn("private detail", str(failure))
            self.assertFalse(self.controller.check())
            self.controller = self.new_controller()
            self.server.updates = self.controller
            self.assertEqual(self.controller.status()["nextAutoAt"], now + interval)
            self.clock.return_value = now + interval - 1
            self.assertFalse(self.controller.check(automatic=True))
            self.clock.return_value += 1
        self.source.latest.side_effect = None
        self.assertTrue(self.controller.check(automatic=True))
        result = self.wait_result()
        self.assertEqual(result["checkOutcome"], "current")
        self.assertFalse(result["checkMessage"])
        self.assertIsNone(result["checkReason"])
        self.assertEqual(result["nextAutoAt"], self.clock.return_value + CHECK_INTERVAL)
        self.assertEqual(self.controller.store.read_preferences()["transientFailures"], 0)

    def test_categorizes_wrapped_network_failures_without_saving_request_details(self):
        for cause, reason, interval in (
            (URLError(TimeoutError("private detail")), "timeout", 900),
            (URLError(socket.gaierror("private detail")), "dns", 900),
            (URLError(ssl.SSLError("private detail")), "tls", CHECK_INTERVAL),
            (HTTPError("private detail", 503, "Unavailable", {}, None), "service", 900),
            (HTTPError("private detail", 403, "Refused", {}, None), "http", CHECK_INTERVAL),
        ):
            with self.subTest(reason=reason):
                self.source.latest.side_effect = None
                self.assertTrue(self.controller.check())
                success = self.wait_result()
                self.clock.return_value += CHECK_CACHE_SECONDS
                error = ReleaseError("private detail")
                error.__cause__ = cause
                self.source.latest.side_effect = error
                self.assertTrue(self.controller.check())
                state = self.wait_result()
                self.assertEqual(state["checkReason"], reason)
                self.assertEqual(state["nextAutoAt"], self.clock.return_value + interval)
                self.assertEqual(state["lastSuccessfulCheck"], success["lastChecked"])
                self.assertNotIn("private detail", str(self.controller.store.read_preferences()))
                self.assertNotIn("private detail", str(state))
                self.assertEqual(self.new_controller().status()["checkMessage"], state["checkMessage"])
                self.clock.return_value += 11

    def test_invalid_manifest_clears_old_install_offer_and_skips_fast_retries(self):
        self.source.latest.return_value = {"version": "v0.2.1"}
        self.assertTrue(self.controller.check())
        self.assertTrue(self.wait_result()["installable"])
        self.clock.return_value += CHECK_CACHE_SECONDS
        self.source.latest.side_effect = ReleaseError("private detail")
        self.assertTrue(self.controller.check())
        result = self.wait_result()
        self.assertIsNone(result["available"])
        self.assertEqual(result["checkOutcome"], "invalid-manifest")
        self.assertFalse(result["installable"])
        self.assertFalse(self.controller.apply("v0.2.1"))
        self.assertEqual(result["nextAutoAt"], self.clock.return_value + CHECK_INTERVAL)
        self.assertEqual(self.new_controller().status()["checkOutcome"], "invalid-manifest")

    def test_auto_disabled_and_rate_limits_override_normal_retry_times(self):
        self.controller.set_auto_check(False)
        self.source.latest.side_effect = OSError("disconnected")
        self.assertTrue(self.controller.check())
        self.assertEqual(self.wait_result()["nextAutoAt"], 0)
        self.clock.return_value += 901
        self.assertFalse(self.new_controller().check(automatic=True))
        self.source.latest.side_effect = RateLimited(1800)
        self.assertTrue(self.controller.check())
        self.assertEqual(self.wait_result()["retryAt"], self.clock.return_value + 1800)
        self.assertTrue(self.controller.set_auto_check(True))
        self.assertFalse(self.controller.check(automatic=True))
        self.assertEqual(self.controller.store.read_preferences()["transientFailures"], 0)

    def test_version_change_invalidates_previous_check_outcome_but_keeps_rate_limit(self):
        self.controller.store.write_preferences({
            "checkOutcome": "current", "checkedVersion": "v0.2.1",
            "lastChecked": "2027-01-15T08:00:00+00:00",
        })
        current = self.new_controller("v0.2.0").status()
        self.assertIsNone(current["checkOutcome"])
        self.assertIsNone(current["lastChecked"])
        self.assertEqual(self.new_controller("v0.2.1").status()["checkOutcome"], "current")
        self.controller.store.write_preferences({
            "checkOutcome": "rate-limited", "checkedVersion": "v0.2.1",
            "retryAt": self.clock.return_value + 30,
        })
        restarted = self.new_controller("v0.2.0")
        self.assertEqual(restarted.status()["checkOutcome"], "rate-limited")
        self.assertEqual(restarted.status()["retryAt"], self.clock.return_value + 30)
        self.assertFalse(restarted.check())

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
