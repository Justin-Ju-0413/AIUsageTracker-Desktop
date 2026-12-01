import json
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import dashboard


class AnalyticsTests(unittest.TestCase):
    def test_midnight_preserves_natural_day_and_thirty_day_window(self):
        before = datetime(2026, 12, 31, 23, 59, 59)
        afterward = before + timedelta(seconds=1)
        history = {"days": {"2026-12-31": {"codex": {"demo": {"tokens": 99}}}}}
        former = dashboard.build_analytics_payload(history, before)
        later = dashboard.build_analytics_payload(history, afterward)

        self.assertEqual(len(later["days"]), 30)
        self.assertEqual(later["days"][0]["date"], "2026-12-03")
        self.assertEqual(former["days"][-1], later["days"][-2])
        self.assertEqual(later["days"][-1], {"date": "2027-01-01", "rows": [], "has_records": False})
        self.assertEqual(later["updated"], "00:00:00")

    def test_alias_merge_and_missing_measurements(self):
        rows = dashboard.analytics_day_rows({
            "workbuddy": {"DeepSeek Flash": {"tokens": 8, "input": 0, "output": 8}},
            "workbuddy-cn": {"DeepSeek-V4.1-Flash": {"tokens": 4, "input": 0}},
            "codex": {"demo": {"tokens": 0, "output": 0}},
        })
        by_source = {row["source_id"]: row for row in rows}

        self.assertEqual(len(rows), 2)
        self.assertEqual(by_source["workbuddy"]["tokens"], 12)
        self.assertEqual(by_source["workbuddy"]["input"], 0)
        self.assertIsNone(by_source["workbuddy"]["output"])
        self.assertIsNone(by_source["codex"]["input"])
        self.assertEqual(by_source["codex"]["output"], 0)

    def test_collection_time_and_only_exact_cache_matches(self):
        now = datetime(2026, 12, 1, 10, 21, 0, tzinfo=timezone.utc)
        day = now.date().isoformat()
        history = {
            "lastUpdated": int((now - timedelta(minutes=2)).timestamp() * 1000),
            "days": {day: {
                "codex": {
                    "demo": {"tokens": 12, "input": 8, "output": 4},
                    "zero": {"tokens": 5, "input": 4, "output": 1},
                    "mismatch": {"tokens": 6},
                    "invalid-split": {"tokens": 12, "input": 3},
                },
                "workbuddy": {"demo": {"tokens": 12}},
            }},
        }
        status = {"state": "different", "checked_at": now.isoformat(), "delta": 1}
        cache = {
            (day, "demo"): (12, 7), (day, "zero"): (5, 0), (day, "mismatch"): (7, 1),
            (day, "invalid-split"): (12, 8),
        }
        result = dashboard.build_analytics_payload(history, now, (status, cache))
        rows = {(row["source_id"], row["model"]): row for row in result["days"][-1]["rows"]}

        self.assertEqual(result["history_updated_at"], "2026-12-01T10:19:00+00:00")
        self.assertEqual(result["updated"], "10:21:00")
        self.assertEqual(result["codex_check"], status)
        self.assertEqual(rows["codex", "demo"]["cached_input"], 7)
        self.assertEqual(rows["codex", "demo"]["tokens"], 12)
        self.assertEqual(rows["codex", "zero"]["cached_input"], 0)
        for key in (("codex", "mismatch"), ("codex", "invalid-split"), ("workbuddy", "demo")):
            self.assertNotIn("cached_input", rows[key])
        self.assertIsNone(dashboard.build_analytics_payload({"days": {}}, now)["history_updated_at"])


class DashboardHttpTests(unittest.TestCase):
    def setUp(self):
        class FixtureHandler(dashboard.Handler):
            window_controls = False

            def load_history(self):
                return self.server.history

            def load_quotas(self):
                return self.server.quotas

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        self.server.history = {"days": {}}
        self.server.quotas = {"providers": [{"provider_id": "demo", "used_percent": 60}]}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.opener = build_opener(ProxyHandler({}))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def get(self, route):
        return self.opener.open(f"http://127.0.0.1:{self.server.server_port}{route}", timeout=4)

    def test_invalid_history_still_serves_quotas(self):
        now = datetime(2026, 12, 1, 12)
        self.server.history = {"days": {now.date().isoformat(): {"codex": {"bad": {"tokens": -1}}}}}
        with patch.object(dashboard, "datetime", wraps=datetime) as clock, self.assertRaises(HTTPError) as error:
            clock.now.return_value = now
            self.get("/analytics.json")
        with error.exception as response:
            self.assertEqual(response.code, 503)
            self.assertFalse(json.load(response)["window_controls"])
        with self.get("/data.json") as response:
            payload = json.load(response)
        self.assertEqual(payload["quotas"][0]["details"][0]["used"], 60)
        self.assertEqual(payload["quota_error"], "")

    def test_invalid_quota_still_serves_analytics(self):
        self.server.quotas = {"providers": [{"used_percent": "nan"}]}
        with self.get("/data.json") as response:
            payload = json.load(response)
        self.assertEqual(payload["quotas"], [])
        self.assertTrue(payload["quota_error"])
        with self.get("/analytics.json") as response:
            payload = json.load(response)
        self.assertEqual(len(payload["days"]), 30)
        self.assertFalse(payload["window_controls"])

    def test_analytics_serves_codex_checker_results(self):
        now = datetime(2026, 12, 1, 12)
        today = now.date().isoformat()
        self.server.history = {"days": {today: {"codex": {"demo": {"tokens": 45, "input": 42}}}}}
        status = {"state": "lagging", "checked_at": "2026-12-01T12:00:00+00:00", "delta": 60}

        class FixtureChecker:
            def snapshot(self, day):
                return status, {(day, "demo"): (45, 30)}

        self.server.codex_checker = FixtureChecker()
        with patch.object(dashboard, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            with self.get("/analytics.json") as response:
                payload = json.load(response)
        row = next(day["rows"][0] for day in payload["days"] if day["date"] == today)
        self.assertEqual(payload["codex_check"], status)
        self.assertEqual((row["tokens"], row["cached_input"]), (45, 30))

    def test_demo_handler_blocks_every_native_action_and_serves_assets(self):
        with patch.object(dashboard, "win_move") as move, patch.object(dashboard, "win_pin") as pin, \
             patch.object(dashboard, "win_close") as close:
            for route in ("/move?dx=5", "/pin?toggle=1", "/close"):
                with self.subTest(route=route), self.assertRaises(HTTPError) as error:
                    self.get(route)
                with error.exception as response:
                    self.assertEqual(response.code, 403)
            for native_call in (move, pin, close):
                native_call.assert_not_called()
        with self.get("/?demo=1") as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"/analytics.json", response.read())
        with self.get("/logo.png") as response:
            self.assertEqual(response.headers.get_content_type(), "image/png")
