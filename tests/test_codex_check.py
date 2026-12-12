import json
import subprocess
import threading
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

from overlay.codex_check import CodexChecker, parse_report


TODAY = "2026-12-02"
TOMORROW = "2026-12-03"
MODEL = "model-a"


def daily_report(day=TODAY, models=None):
    if models is None:
        models = {MODEL: {"totalTokens": 10, "cacheReadTokens": 4}}
    total = sum(counts["totalTokens"] for counts in models.values())
    return {"daily": [{"date": day, "models": models, "totalTokens": total}], "totals": {"totalTokens": total}}


def runner_result(report):
    return SimpleNamespace(stdout=json.dumps(report))


class CodexCheckerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat(TODAY + "T14:30:12")
        self.history = Mock(return_value={(TODAY, MODEL): 10})
        self.runner = Mock(return_value=runner_result(daily_report()))
        self.checker = CodexChecker(
            r"C:\Tools with spaces\ccusage.exe", "Asia/Shanghai", self.history, str.lower,
            runner=self.runner, clock=lambda: self.now,
        )

    def check(self, expected, delta, today=TODAY):
        self.checker._check_once()
        status, cache = self.checker.snapshot(today)
        self.assertEqual(status["state"], expected)
        self.assertEqual(status["delta"], delta)
        self.assertTrue(status["checked_at"].startswith(today + "T"))
        return cache

    def test_matches_today_and_uses_an_offline_padded_command(self):
        self.assertEqual(self.checker.snapshot(TODAY)[0]["state"], "pending")
        self.assertEqual(self.check("current", 0), {(TODAY, MODEL): (10, 4)})
        args, kwargs = self.runner.call_args
        self.assertEqual(args[0], [
            r"C:\Tools with spaces\ccusage.exe", "codex", "daily", "--offline", "--no-cost",
            "--timezone", "Asia/Shanghai", "--json", "--since", "2026-11-02", "--until", TOMORROW,
        ])
        self.assertEqual(kwargs["env"]["CCUSAGE_TELEMETRY_DISABLED"], "1")
        self.assertFalse(kwargs.get("shell", False))
        self.assertGreater(kwargs["timeout"], 0)

    def test_local_window_discards_both_buffer_days_after_validating_the_report(self):
        self.now = datetime(2024, 3, 29, 1)
        dates = ["2024-02-28", "2024-02-29", "2024-03-29", "2024-03-30"]
        report = {"daily": [daily_report(day)["daily"][0] for day in dates], "totals": {"totalTokens": 40}}
        self.runner.return_value = runner_result(report)
        self.history.return_value = {(day, MODEL): 10 for day in dates}
        kept = self.check("current", 0, "2024-03-29")
        self.assertEqual(set(kept), {("2024-02-29", MODEL), ("2024-03-29", MODEL)})
        self.assertEqual(self.checker.snapshot("2024-03-29")[0]["completed"], {
            "first": "2024-02-29", "last": "2024-03-28", "recorded": 1, "matched": 1, "differences": [],
        })
        report["totals"]["totalTokens"] -= 10
        self.runner.return_value = runner_result(report)
        self.assertEqual(self.check("unavailable", None, "2024-03-29"), {})
        self.assertEqual(self.checker.snapshot("2024-03-29")[0]["reason"], "report")

    def test_closed_days_compare_models_and_distinguish_absence_from_zero(self):
        report = {"daily": [daily_report(day)["daily"][0] for day in ("2026-11-03", "2026-11-04", TODAY)],
                  "totals": {"totalTokens": 30}}
        self.runner.return_value = runner_result(report)
        self.history.return_value = {(TODAY, MODEL): 10, ("2026-11-04", "other"): 10, ("2026-12-01", MODEL): 0}
        self.check("current", 0)
        closed = self.checker.snapshot(TODAY)[0]["completed"]
        self.assertEqual((closed["recorded"], closed["matched"]), (3, 0))
        self.assertEqual(closed["differences"], [
            {"date": "2026-12-01", "report_tokens": None, "history_tokens": 0},
            {"date": "2026-11-04", "report_tokens": 10, "history_tokens": 10},
            {"date": "2026-11-03", "report_tokens": 10, "history_tokens": None},
        ])

    def test_older_breakdowns_are_loaded_once_and_never_change_recent_comparison(self):
        self.checker.cache_days = 365
        old = "2025-12-03"
        self.runner.return_value = runner_result({
            "daily":[daily_report(old)["daily"][0],daily_report()["daily"][0]],
            "totals":{"totalTokens":20},
        })
        self.assertEqual(self.check("current",0)[(old,MODEL)],(10,4))
        self.assertEqual(self.runner.call_args.args[0][-3],"2025-12-02")
        self.assertEqual(self.checker.snapshot(TODAY)[0]["completed"]["recorded"],0)
        self.runner.return_value = runner_result(daily_report())
        self.assertIn((old,MODEL),self.check("current",0))
        self.assertEqual(self.runner.call_args.args[0][-3],"2026-11-02")
        self.assertEqual(self.runner.call_count,2)
        self.now = datetime.fromisoformat(TOMORROW+"T00:01")
        self.history.return_value = {(TOMORROW, MODEL):10}
        self.runner.return_value = runner_result(daily_report(TOMORROW))
        self.assertNotIn((old,MODEL),self.check("current",0,TOMORROW))
        self.assertEqual(self.runner.call_args.args[0][-3],"2025-12-03")

    def test_failed_long_report_returns_to_the_short_query_next_minute(self):
        self.checker.cache_days = 365
        self.runner.side_effect = [subprocess.TimeoutExpired("ccusage",30),runner_result(daily_report())]
        self.assertEqual(self.check("unavailable",None),{})
        self.check("current",0)
        self.assertEqual(self.runner.call_args.args[0][-3],"2026-11-02")

    def test_two_ahead_checks_then_history_catches_up(self):
        self.history.return_value = {(TODAY, MODEL): 6}
        self.check("pending", 4)
        self.check("lagging", 4)
        self.history.return_value = {(TODAY, MODEL): 10}
        self.check("current", 0)
        self.history.return_value = {(TODAY, MODEL): 8}
        self.check("pending", 2)

    def test_active_session_reaches_previous_cutoff_before_new_usage_arrives(self):
        self.history.return_value = {(TODAY, MODEL): 6}
        self.check("pending", 4)
        for collected, expected in ((10, 20), (21, 31), (32, 42)):
            self.history.return_value = {(TODAY, MODEL): collected}
            self.runner.return_value = runner_result(daily_report(models={MODEL: {"totalTokens": expected}}))
            self.check("advancing", 10)
        self.check("lagging", 10)
        self.history.return_value = {(TODAY, MODEL): 42}
        self.check("current", 0)

    def test_another_models_growth_cannot_mask_an_unreached_cutoff(self):
        self.history.return_value = {(TODAY, MODEL): 7}
        self.check("pending", 3)
        self.history.return_value = {(TODAY, MODEL): 8, (TODAY, "other"): 20}
        self.runner.return_value = runner_result(daily_report(models={
            MODEL: {"totalTokens": 10}, "other": {"totalTokens": 30},
        }))
        self.check("lagging", 12)

    def test_mismatch_detects_equal_total_with_different_model_and_negative_delta(self):
        self.history.return_value = {(TODAY, "model-b"): 10}
        self.check("different", 0)
        self.history.return_value = {(TODAY, MODEL): 11}
        self.check("different", -1)

    def test_error_clears_cache_and_ahead_streak(self):
        self.history.return_value = {}
        self.check("pending", 10)
        self.runner.side_effect = subprocess.TimeoutExpired("ccusage", 30)
        self.assertEqual(self.check("unavailable", None), {})
        self.assertEqual(self.checker.snapshot(TODAY)[0]["reason"], "timeout")
        self.runner.side_effect = FileNotFoundError("private-path")
        self.assertEqual(self.check("unavailable", None), {})
        self.assertEqual(self.checker.snapshot(TODAY)[0]["reason"], "command")
        self.assertNotIn("private-path", str(self.checker.snapshot(TODAY)))
        self.runner.side_effect = None
        self.check("pending", 10)
        self.history.side_effect = OSError("history could not be read")
        self.assertEqual(self.check("unavailable", None), {})
        self.assertEqual(self.checker.snapshot(TODAY)[0]["reason"], "history")

    def test_today_rollover_and_idle_empty_day(self):
        self.history.return_value = {}
        self.check("pending", 10)
        self.check("lagging", 10)
        self.assertEqual(self.checker.snapshot(TOMORROW), (
            {"state": "pending", "checked_at": None, "delta": None}, {},
        ))
        self.now = datetime.fromisoformat(TOMORROW + "T00:01:02")
        self.runner.return_value = runner_result(daily_report(TOMORROW))
        self.check("pending", 10, TOMORROW)
        self.runner.return_value = runner_result({"daily": [], "totals": {"totalTokens": 0}})
        self.assertEqual(self.check("current", 0, TOMORROW), {})

    def test_background_start_is_single_flight_and_stop_waits_for_worker(self):
        started = threading.Event()
        finish = threading.Event()

        def wait_for_test(*args, **kwargs):
            started.set()
            finish.wait(3)
            return runner_result(daily_report())

        self.runner.side_effect = wait_for_test
        try:
            self.checker.start()
            self.assertTrue(started.wait(3))
            self.checker.start()
            self.runner.assert_called_once()
        finally:
            finish.set()
            self.checker.stop()
        self.runner.assert_called_once()
        self.assertEqual(self.checker.snapshot(TODAY)[0]["state"], "current")


class ReportParsingTests(unittest.TestCase):
    def test_aliases_sum_cache_without_counting_it_twice(self):
        report = daily_report(models={
            "Model-A": {"totalTokens": 8, "cacheReadTokens": 5, "inputTokens": 2, "outputTokens": 1},
            "model-a": {"totalTokens": 2, "cacheReadTokens": 0},
            "model-b": {"totalTokens": 7, "cacheReadTokens": 0},
        })
        usage, cache = parse_report(report, str.lower)
        self.assertEqual(usage, {(TODAY, MODEL): 10, (TODAY, "model-b"): 7})
        self.assertEqual(cache, {(TODAY, MODEL): (10, 5), (TODAY, "model-b"): (7, 0)})

    def test_missing_cache_in_any_alias_drops_only_that_breakdown(self):
        report = daily_report(models={
            MODEL: {"totalTokens": 7, "cacheReadTokens": 2},
            "Model-A": {"totalTokens": 3},
            "model-b": {"totalTokens": 7, "cacheReadTokens": 0},
        })
        usage, cache = parse_report(report, str.lower)
        self.assertEqual(usage[(TODAY, MODEL)], 10)
        self.assertEqual(cache, {(TODAY, "model-b"): (7, 0)})

    def test_rejects_invalid_cache_and_inconsistent_totals(self):
        for counts in [
            {"totalTokens": 8, "cacheReadTokens": 9},
            {"totalTokens": 8, "cacheReadTokens": -1},
            {"totalTokens": 8, "cacheReadTokens": True},
            {"totalTokens": 8, "cacheReadTokens": 2, "inputTokens": 2, "outputTokens": 1},
        ]:
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                parse_report(daily_report(models={MODEL: counts}), str.lower)
        report = daily_report()
        report["totals"]["totalTokens"] += 1
        with self.assertRaises(ValueError):
            parse_report(report, str.lower)
