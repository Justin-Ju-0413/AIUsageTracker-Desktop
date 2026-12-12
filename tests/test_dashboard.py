import json
import sys
import tempfile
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

    def test_history_start_uses_a_recorded_day_outside_the_default_window(self):
        now = datetime(2026, 12, 1, 12)
        records = {
            "2023-01-01": {"codex": {}},
            "2023-02-31": {"codex": {"demo": {"tokens": 42}}},
            "2023-03-01": {"codex": {"demo": {"tokens": -1}}},
            "2023-12-31": {"codex": {"demo": {"tokens": 0}}},
            "2027-01-01": {"codex": {"demo": {"tokens": 42}}},
        }
        result = dashboard.build_analytics_payload({"days": records}, now)
        self.assertEqual(result["history_start"], "2023-12-31")
        self.assertEqual(len(result["days"]), 30)
        self.assertFalse(any(day["has_records"] for day in result["days"]))
        for no_past_records in ({}, {"2027-01-01": records["2027-01-01"]}):
            result = dashboard.build_analytics_payload({"days": no_past_records}, now)
            self.assertIsNone(result["history_start"])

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


class CollectorTests(unittest.TestCase):
    def test_history_timestamps_distinguish_quiet_clock_skew_and_missing(self):
        now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
        for age, expected in ((0, "recent"), (299, "recent"), (300, "quiet"), (-90, "clock")):
            history = {"lastUpdated": int((now.timestamp() - age) * 1000)}
            with self.subTest(age=age):
                state = dashboard.collector_status(history, now)
                self.assertEqual(state["state"], expected)
                self.assertEqual(state["age_seconds"], max(0, age))
        for bad in (None, -1, True, "now", 10**200):
            self.assertEqual(dashboard.collector_status({"lastUpdated": bad}, now)["state"], "undated")

    def test_feed_reports_remaining_bytes_without_exposing_paths_or_reading_events(self):
        with tempfile.TemporaryDirectory() as root:
            history = Path(root) / "history.json"
            feed = history.parent / "codex-sync" / "feed" / "rollout-ccusage.jsonl"
            feed.parent.mkdir(parents=True)
            def snapshot(offset):
                return dashboard.feed_status({"fileOffsets": {"codex": {str(feed): offset}}}, history)
            self.assertEqual(snapshot(0), {"state": "missing"})
            feed.write_bytes(b"test log")
            pending = snapshot(3)
            self.assertEqual((pending["state"], pending["pending_bytes"]), ("pending", 5))
            self.assertNotIn(root, str(pending))
            self.assertEqual(snapshot(8)["state"], "consumed")
            self.assertEqual(snapshot(9)["state"], "rebuilding")
            for offset in (True, -1, "8"):
                self.assertEqual(snapshot(offset)["state"], "unknown")
            with patch.object(Path, "stat", side_effect=PermissionError("private path")):
                self.assertEqual(snapshot(0), {"state": "unreadable"})

    def test_arbitrary_offsets_never_trigger_filesystem_access(self):
        with patch.object(Path, "stat", side_effect=AssertionError("unexpected file probe")):
            for offsets in (None, [], {"codex": [1]}, {"codex": {"elsewhere/rollout-ccusage.jsonl": 3}}):
                result = dashboard.feed_status({"fileOffsets": offsets}, "history.json")
                self.assertEqual(result, {"state": "unknown"})

    def test_classify_missing_and_damaged_files_and_accept_bom(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "history.json"
            with patch.object(dashboard, "HISTORY", str(path)):
                self.assertEqual(dashboard.read_history()["_error"], "missing")
                path.write_text("{", encoding="utf-8")
                self.assertEqual(dashboard.read_history()["_error"], "invalid")
                path.write_text('{"days":{}}', encoding="utf-8-sig")
                self.assertEqual(dashboard.read_history(), {"days": {}})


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
            payload = json.load(response)
            self.assertFalse(payload["window_controls"])
            self.assertEqual(payload["collector"], {"state": "invalid"})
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
        self.assertEqual(payload["collector"]["state"], "undated")
        self.assertEqual(payload["codex_check"]["reason"], "disabled")

    def test_no_private_history_errors_or_offsets_in_responses(self):
        self.server.history = {"_error": "private-path", "days": {}}
        with self.assertRaises(HTTPError) as caught:
            self.get("/analytics.json")
        with caught.exception as response:
            payload = json.load(response)
            self.assertNotIn("private-path", str(payload))
            self.assertEqual(payload["collector"]["state"], "invalid")
        self.server.codex_config = "incomplete"
        self.server.history = {"days": {}, "fileOffsets": {"codex": {"private-path": 55}}}
        with self.get("/analytics.json") as response:
            payload = json.load(response)
            self.assertNotIn("private-path", str(payload))
            self.assertEqual(payload["codex_check"]["reason"], "incomplete")
        with self.get("/analytics.json?start=2024-02-01&end=2024-02-29") as response:
            self.assertNotIn("collector", json.load(response))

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

    def test_analytics_serves_an_inclusive_leap_year_and_distinguishes_gaps(self):
        today = datetime(2026, 12, 1, 12)
        self.server.history = {"days": {
            "2023-12-31": {"codex": {"demo": {"tokens": 1}}},
            "2024-02-29": {"codex": {"demo": {"tokens": 0}}},
            "2024-12-31": {"codex": {"demo": {"tokens": 45, "input": 42}}},
        }}

        class FixtureChecker:
            def snapshot(self, day):
                return {"state": "current", "checked_at": None, "delta": 0}, {("2024-12-31", "demo"): (45, 30)}

        self.server.codex_checker = FixtureChecker()
        with patch.object(dashboard, "datetime", wraps=datetime) as clock:
            clock.now.return_value = today
            with self.get("/analytics.json?start=2024-01-01&end=2024-12-31") as response:
                payload = json.load(response)
        self.assertEqual(payload["today"], "2026-12-01")
        self.assertEqual(payload["history_start"], "2023-12-31")
        self.assertEqual(len(payload["days"]), 366)
        self.assertEqual(payload["days"][0], {"date": "2024-01-01", "rows": [], "has_records": False})
        leap_day = payload["days"][59]
        self.assertEqual(leap_day["date"], "2024-02-29")
        self.assertTrue(leap_day["has_records"])
        self.assertEqual(leap_day["rows"][0]["tokens"], 0)
        self.assertEqual(payload["days"][-1]["date"], "2024-12-31")
        self.assertEqual(payload["days"][-1]["rows"][0]["cached_input"], 30)

    def test_analytics_rejects_invalid_calendar_queries_and_accepts_a_single_day(self):
        invalid_queries = (
            "start=2024-01-01",
            "start=&end=2024-01-01",
            "start=20240101&end=2024-01-01",
            "start=2024-2-01&end=2024-02-01",
            "start=2025-02-29&end=2025-03-01",
            "start=2024-01-01&start=2024-01-02&end=2024-12-31",
            "start=2024-01-01&end=2024-01-01&end=2024-01-02",
            "start=2024-01-02&end=2024-01-01",
            "start=2024-01-01&end=2025-01-01",
            "start=2026-12-01&end=2026-12-02",
            "start=2024-01-01&unknown=2024-01-01",
        )
        with patch.object(dashboard, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 1, 12)
            for query in invalid_queries:
                with self.subTest(query=query), self.assertRaises(HTTPError) as error:
                    self.get(f"/analytics.json?{query}")
                with error.exception as response:
                    self.assertEqual(response.code, 400)
                    self.assertFalse(json.load(response)["window_controls"])
            with self.get("/analytics.json?start=2026-12-01&end=2026-12-01") as response:
                payload = json.load(response)
                self.assertEqual([day["date"] for day in payload["days"]], ["2026-12-01"])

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

    def test_chart_script_is_served_only_at_its_exact_asset_route(self):
        with self.get("/usage_charts.js?asset=1") as response:
            self.assertEqual(response.headers.get_content_type(), "application/javascript")
            self.assertEqual(response.read(), Path(dashboard.USAGE_CHARTS_PATH).read_bytes())
        with self.get("/usage_charts.js/not-an-asset") as response:
            self.assertEqual(response.headers.get_content_type(), "text/html")
