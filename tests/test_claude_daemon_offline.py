"""Offline tests for overlay/claude_daemon.py, collect locking and the
Claude collector admin endpoints in overlay/dashboard.py."""
import json
import os
import subprocess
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
import claude_collector as cc
import claude_daemon as cd
import dashboard as app


def assistant_event(ts, model="claude-opus-5-5", input_tokens=10, cache_creation=0,
                    cache_read=0, output_tokens=20):
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "model": model,
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
        },
    }


def write_jsonl(path, events):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event) + "\n")


def append_jsonl(path, events):
    with open(path, "a", encoding="utf-8") as f:
        for event in events:
            f.write(json.dumps(event) + "\n")


class DaemonTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.claude_dir = self.root / "claude"
        self.projects = self.claude_dir / "projects"
        self.projects.mkdir(parents=True)
        self.history_path = self.root / "history.json"
        self.config_path = self.root / "claude-collector.json"
        self.status_path = self.root / cd.DAEMON_STATUS_NAME
        self.lock_path = self.root / cd.DAEMON_LOCK_NAME

    def make_daemon(self, managed=False, **config):
        settings = {
            "daemon_enabled": True,
            "daemon_debounce_seconds": 5.0,
            "daemon_poll_seconds": 0.2,
            "daemon_interval_seconds": 0.0,
        }
        settings.update(config)
        self.config_path.write_text(json.dumps(settings), encoding="utf-8")
        return cd.ClaudeDaemon(
            self.claude_dir, self.history_path, self.config_path,
            status_path=self.status_path, managed=managed,
        )

    def history(self):
        with open(self.history_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def claude_day(self, day):
        return self.history()["days"].get(day, {}).get("claude-code", {})

    def session(self, name="s.jsonl", project="proj"):
        return self.projects / project / name


class DebounceTests(DaemonTestCase):
    def test_changes_within_debounce_are_merged_into_one_collect(self):
        daemon = self.make_daemon()
        session = self.session()
        self.assertIsNone(daemon.tick(now=0.0))  # baseline snapshot
        self.assertEqual(daemon.collect_count, 0)

        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        daemon.tick(now=1.0)
        self.assertEqual(daemon.collect_count, 0)

        daemon.tick(now=3.0)  # quiet since the 1.0 poll: 2 s, below the 5 s debounce
        self.assertEqual(daemon.collect_count, 0)
        self.assertFalse(self.history_path.exists())

        append_jsonl(session, [assistant_event("2026-12-21T10:00:05Z", output_tokens=5)])
        daemon.tick(now=4.0)  # new write restarts the quiet period at the 3.0 poll
        self.assertEqual(daemon.collect_count, 0)

        daemon.tick(now=7.0)  # 4 s since the 3.0 poll
        self.assertEqual(daemon.collect_count, 0)

        daemon.tick(now=8.0)  # 5 s since the last write -> one collect for both writes
        self.assertEqual(daemon.collect_count, 1)
        self.assertEqual(daemon.last_result["tokens_collected"], 45)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 45)

        daemon.tick(now=20.0)  # nothing new, nothing due
        self.assertEqual(daemon.collect_count, 1)

    def test_single_write_is_collected_within_debounce_of_the_poll_before_it(self):
        daemon = self.make_daemon(daemon_debounce_seconds=5.0)
        session = self.session()
        daemon.tick(now=0.0)
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        daemon.tick(now=1.0)  # detected; quiet period anchored at 0.0
        daemon.tick(now=4.9)
        self.assertEqual(daemon.collect_count, 0)
        daemon.tick(now=5.0)
        self.assertEqual(daemon.collect_count, 1)

    def test_wait_seconds_shortens_sleep_to_the_debounce_expiry(self):
        daemon = self.make_daemon(daemon_debounce_seconds=5.0, daemon_poll_seconds=1.0)
        now = [10.0]
        daemon.clock = lambda: now[0]
        options = daemon.options()
        self.assertEqual(daemon._wait_seconds(options), 1.0)
        daemon.pending_since = 7.5
        self.assertEqual(daemon._wait_seconds(options), 1.0)  # 2.5 s left, poll is sooner
        daemon.pending_since = 5.5
        self.assertAlmostEqual(daemon._wait_seconds(options), 0.5)  # debounce expires first
        daemon.pending_since = 0.0
        self.assertEqual(daemon._wait_seconds(options), 0.0)  # already due

    def test_new_file_is_detected_and_collected(self):
        daemon = self.make_daemon(daemon_debounce_seconds=0.0)
        daemon.tick(now=0.0)
        session = self.session("new-session.jsonl", "proj-new")
        write_jsonl(session, [assistant_event("2026-12-22T09:00:00Z", input_tokens=1, output_tokens=2)])
        daemon.tick(now=1.0)
        self.assertEqual(daemon.collect_count, 1)
        self.assertEqual(self.claude_day("2026-12-22")["claude-opus-5-5"]["tokens"], 3)
        self.assertEqual(daemon.last_result["files_processed"], 1)

    def test_appended_file_triggers_incremental_collect(self):
        daemon = self.make_daemon(daemon_debounce_seconds=0.0)
        session = self.session()
        daemon.tick(now=0.0)  # baseline snapshot: nothing seen yet
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        daemon.tick(now=1.0)
        self.assertEqual(daemon.collect_count, 1)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)

        append_jsonl(session, [assistant_event("2026-12-21T11:00:00Z", output_tokens=7)])
        daemon.tick(now=2.0)
        self.assertEqual(daemon.collect_count, 2)
        self.assertEqual(daemon.last_result["tokens_collected"], 17)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 47)

    def test_non_jsonl_files_are_ignored(self):
        daemon = self.make_daemon(daemon_debounce_seconds=0.0)
        daemon.tick(now=0.0)
        other = self.projects / "proj" / "notes.txt"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("not a session\n", encoding="utf-8")
        daemon.tick(now=1.0)
        self.assertEqual(daemon.collect_count, 0)

    def test_interval_fallback_collects_a_session_that_never_goes_quiet(self):
        daemon = self.make_daemon(daemon_debounce_seconds=5.0, daemon_interval_seconds=10.0)
        session = self.session()
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        daemon.tick(now=0.0)  # baseline snapshot, last_collect = 0
        for second in range(1, 11):
            append_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
            daemon.tick(now=float(second))
            if second < 10:
                self.assertEqual(daemon.collect_count, 0, f"collected early at t={second}")
        self.assertEqual(daemon.collect_count, 1)
        self.assertEqual(daemon.last_result["tokens_collected"], 330)

    def test_interval_collects_when_idle(self):
        daemon = self.make_daemon(daemon_debounce_seconds=5.0, daemon_interval_seconds=10.0)
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        daemon.tick(now=0.0)  # baseline only, last_collect = 0
        self.assertEqual(daemon.collect_count, 0)
        daemon.tick(now=5.0)
        self.assertEqual(daemon.collect_count, 0)
        daemon.tick(now=10.0)  # interval due even though the snapshot never changed
        self.assertEqual(daemon.collect_count, 1)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)


class LifecycleTests(DaemonTestCase):
    def test_stop_file_ends_the_watcher_and_is_removed(self):
        daemon = self.make_daemon()
        daemon.tick(now=0.0)
        cd.request_stop(self.status_path)
        self.assertTrue((self.root / cd.DAEMON_STOP_NAME).exists())
        self.assertEqual(daemon.tick(now=1.0), "stop")
        self.assertFalse((self.root / cd.DAEMON_STOP_NAME).exists())

    def test_managed_watcher_stops_when_disabled_in_config(self):
        daemon = self.make_daemon(managed=True, daemon_enabled=False)
        self.assertEqual(daemon.tick(now=0.0), "stop")
        stop = threading.Event()
        daemon.run(stop)
        status = cd.read_status(self.status_path)
        self.assertEqual(status["state"], "stopped")
        self.assertEqual(daemon.collect_count, 0)
        self.assertFalse(self.history_path.exists())

    def test_manual_watcher_keeps_running_when_config_flag_is_off(self):
        daemon = self.make_daemon(managed=False, daemon_enabled=False)
        self.assertIsNone(daemon.tick(now=0.0))

    def test_config_change_on_disk_is_picked_up_without_restart(self):
        daemon = self.make_daemon(daemon_enabled=True, daemon_debounce_seconds=5.0)
        self.assertTrue(daemon.options()["daemon_enabled"])
        time.sleep(0.02)
        self.config_path.write_text(json.dumps({
            "daemon_enabled": False, "daemon_debounce_seconds": 1.0,
            "daemon_poll_seconds": 0.2, "daemon_interval_seconds": 0.0,
        }), encoding="utf-8")
        os.utime(self.config_path, (time.time() + 5, time.time() + 5))
        options = daemon.options()
        self.assertFalse(options["daemon_enabled"])
        self.assertEqual(options["debounce"], 1.0)

    def test_run_collects_on_startup_and_on_change_until_stop_requested(self):
        daemon = self.make_daemon(daemon_debounce_seconds=0.0, daemon_poll_seconds=0.2)
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        stop = threading.Event()
        thread = threading.Thread(target=daemon.run, args=(stop,), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and daemon.collect_count < 1:
                time.sleep(0.05)
            self.assertEqual(daemon.collect_count, 1)
            self.assertTrue(cd.read_status(self.status_path)["state"] == "running")

            append_jsonl(self.session(), [assistant_event("2026-12-21T10:05:00Z", output_tokens=5)])
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and daemon.collect_count < 2:
                time.sleep(0.05)
            self.assertEqual(daemon.collect_count, 2)
            self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 45)

            cd.request_stop(self.status_path)
            thread.join(5)
            self.assertFalse(thread.is_alive())
        finally:
            stop.set()
            thread.join(5)
        status = cd.read_status(self.status_path)
        self.assertEqual(status["state"], "stopped")
        self.assertFalse(status["running"])

    def test_stop_event_skips_the_loop(self):
        daemon = self.make_daemon()
        stop = threading.Event()
        stop.set()
        daemon.run(stop)
        status = cd.read_status(self.status_path)
        self.assertEqual(status["state"], "stopped")
        self.assertIsNotNone(status["stopped_at"])


class LockAndStatusTests(DaemonTestCase):
    def test_daemon_lock_is_single_instance(self):
        with cd.daemon_lock(self.lock_path) as acquired:
            self.assertTrue(acquired)
            self.assertTrue(cd.daemon_running(self.lock_path))
            with cd.daemon_lock(self.lock_path) as second:
                self.assertFalse(second)
        self.assertFalse(cd.daemon_running(self.lock_path))

    def test_daemon_running_without_lock_file(self):
        self.assertFalse(cd.daemon_running(self.lock_path))

    def test_read_status_missing_file_defaults(self):
        status = cd.read_status(self.status_path)
        self.assertFalse(status["running"])
        self.assertEqual(status["state"], "stopped")
        self.assertIsNone(status["pid"])
        self.assertIsNone(status["last_result"])
        self.assertEqual(status["collect_count"], 0)

    def test_read_status_tolerates_corrupt_or_non_object_file(self):
        self.status_path.write_text("{broken", encoding="utf-8")
        self.assertEqual(cd.read_status(self.status_path)["state"], "stopped")
        self.status_path.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(cd.read_status(self.status_path)["state"], "stopped")

    def test_read_status_uses_pid_liveness_without_lock(self):
        self.status_path.write_text(json.dumps({"state": "running", "pid": os.getpid()}), encoding="utf-8")
        self.assertTrue(cd.read_status(self.status_path)["running"])
        self.status_path.write_text(json.dumps({"state": "running", "pid": 999999999}), encoding="utf-8")
        self.assertFalse(cd.read_status(self.status_path)["running"])

    def test_pid_alive(self):
        self.assertTrue(cd._pid_alive(os.getpid()))
        for invalid in (0, -1, True, "123", None):
            self.assertFalse(cd._pid_alive(invalid))
        process = subprocess.Popen([sys.executable, "-c", "pass"])
        process.wait(30)
        self.assertFalse(cd._pid_alive(process.pid))

    def test_collect_errors_are_recorded_and_cleared_on_success(self):
        daemon = self.make_daemon()

        def busy(*args, **kwargs):
            raise cc.CollectBusy("本机另一次采集尚未结束，请稍后重试。")

        daemon.collector_factory = busy
        self.assertIsNone(daemon.collect("change"))
        self.assertEqual(daemon.collect_count, 0)
        self.assertIn("另一次采集", daemon.last_error)
        self.assertEqual(cd.read_status(self.status_path)["last_error"], daemon.last_error)

        def broken(*args, **kwargs):
            raise RuntimeError("boom")

        daemon.collector_factory = broken
        with self.assertLogs("claude_daemon", level="WARNING"):
            self.assertIsNone(daemon.collect("change"))
        self.assertIn("RuntimeError: boom", daemon.last_error)

        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        daemon.collector_factory = cc.ClaudeCollector
        result = daemon.collect("change")
        self.assertIsNotNone(result)
        self.assertEqual(daemon.collect_count, 1)
        self.assertIsNone(daemon.last_error)
        status = cd.read_status(self.status_path)
        self.assertEqual(status["last_result"]["tokens_collected"], 30)
        self.assertEqual(status["collect_count"], 1)

    def test_disabled_collector_skips_collection(self):
        daemon = self.make_daemon(enabled=False)
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        self.assertIsNone(daemon.collect("change"))
        self.assertEqual(daemon.collect_count, 0)
        self.assertFalse(self.history_path.exists())

    def test_atomic_status_write_leaves_no_temp_files(self):
        daemon = self.make_daemon()
        daemon.write_status("running")
        daemon.write_status("stopped")
        self.assertEqual(sorted(p.name for p in self.root.glob(".claude-daemon-*")), [])
        self.assertEqual(cd.read_status(self.status_path)["state"], "stopped")


class CollectLockTests(DaemonTestCase):
    def test_collect_lock_serializes_threads(self):
        active = 0
        peak = 0
        guard = threading.Lock()
        barrier = threading.Barrier(4)
        failures = []

        def worker():
            try:
                barrier.wait(5)
                with cc.collect_lock(self.history_path, wait=5):
                    nonlocal active, peak
                    with guard:
                        active += 1
                        peak = max(peak, active)
                    time.sleep(0.03)
                    with guard:
                        active -= 1
            except Exception as error:  # pragma: no cover - surfaced below
                failures.append(error)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(failures, [])
        self.assertEqual(peak, 1)

    def test_collect_lock_times_out_with_collect_busy(self):
        holding = threading.Event()
        release = threading.Event()

        def holder():
            with cc.collect_lock(self.history_path, wait=5):
                holding.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        try:
            self.assertTrue(holding.wait(5))
            with self.assertRaises(cc.CollectBusy):
                with cc.collect_lock(self.history_path, wait=0.1):
                    pass
        finally:
            release.set()
            thread.join(5)

        # Once released the lock can be taken again
        with cc.collect_lock(self.history_path, wait=1):
            pass

    def test_collector_run_raises_collect_busy_while_locked(self):
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        holding = threading.Event()
        release = threading.Event()

        def holder():
            with cc.collect_lock(self.history_path, wait=5):
                holding.set()
                release.wait(5)

        thread = threading.Thread(target=holder)
        thread.start()
        original = cc.collect_lock
        try:
            self.assertTrue(holding.wait(5))
            collector = cc.ClaudeCollector(self.claude_dir, self.history_path, cc.CollectorConfig(self.config_path))
            with patch.object(cc, "collect_lock", lambda path: original(path, wait=0.1)):
                with self.assertRaises(cc.CollectBusy):
                    collector.run()
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(self.history_path.exists())

    def test_collect_lock_does_not_create_a_missing_history_directory(self):
        missing = self.root / "nope" / "deeper" / "history.json"
        with cc.collect_lock(missing, wait=0.1):
            pass
        self.assertFalse((self.root / "nope").exists())

    def test_concurrent_collectors_do_not_double_count(self):
        session = self.session()
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        barrier = threading.Barrier(2)
        errors = []

        def worker():
            try:
                barrier.wait(5)
                cc.ClaudeCollector(self.claude_dir, self.history_path,
                                   cc.CollectorConfig(self.config_path)).run()
            except Exception as error:  # pragma: no cover - surfaced below
                errors.append(error)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)


class PartialLineTests(DaemonTestCase):
    def test_incomplete_trailing_line_is_left_for_the_next_run(self):
        session = self.session()
        session.parent.mkdir(parents=True, exist_ok=True)
        first = json.dumps(assistant_event("2026-12-21T10:00:00Z")) + "\n"
        second = json.dumps(assistant_event("2026-12-21T10:00:05Z", output_tokens=5))
        with open(session, "w", encoding="utf-8") as f:
            f.write(first)
            f.write(second[:20])  # writer is mid-line

        config = cc.CollectorConfig(self.config_path)
        result = cc.ClaudeCollector(self.claude_dir, self.history_path, config).run()
        self.assertEqual(result["tokens_collected"], 30)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)

        with open(session, "a", encoding="utf-8") as f:
            f.write(second[20:] + "\n")
        result = cc.ClaudeCollector(self.claude_dir, self.history_path, config).run()
        self.assertEqual(result["tokens_collected"], 15)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 45)


class ConfigTests(DaemonTestCase):
    def test_daemon_defaults(self):
        config = cc.CollectorConfig(self.config_path)
        self.assertFalse(config["daemon_enabled"])
        self.assertEqual(config["daemon_debounce_seconds"], 5.0)
        self.assertEqual(config["daemon_poll_seconds"], 1.0)
        self.assertEqual(config["daemon_interval_seconds"], 300.0)

    def test_invalid_daemon_values_fall_back_to_defaults(self):
        for key, bad in (
            ("daemon_enabled", "yes"),
            ("daemon_debounce_seconds", -1),
            ("daemon_debounce_seconds", 601),
            ("daemon_debounce_seconds", "5"),
            ("daemon_debounce_seconds", True),
            ("daemon_poll_seconds", 0.1),
            ("daemon_poll_seconds", 61),
            ("daemon_interval_seconds", -5),
            ("daemon_interval_seconds", 86401),
            ("daemon_interval_seconds", None),
        ):
            self.config_path.write_text(json.dumps({key: bad}), encoding="utf-8")
            config = cc.CollectorConfig(self.config_path)
            self.assertEqual(config[key], cc.CollectorConfig.DEFAULT_CONFIG[key], f"{key}={bad!r}")

    def test_valid_daemon_values_are_loaded(self):
        self.config_path.write_text(json.dumps({
            "daemon_enabled": True, "daemon_debounce_seconds": 0.0,
            "daemon_poll_seconds": 0.2, "daemon_interval_seconds": 86400.0,
        }), encoding="utf-8")
        config = cc.CollectorConfig(self.config_path)
        self.assertTrue(config["daemon_enabled"])
        self.assertEqual(config["daemon_debounce_seconds"], 0.0)
        self.assertEqual(config["daemon_poll_seconds"], 0.2)
        self.assertEqual(config["daemon_interval_seconds"], 86400.0)

    def test_update_persists_valid_changes(self):
        config = cc.CollectorConfig(self.config_path)
        self.assertTrue(config.update({"daemon_enabled": True, "max_file_size_mb": 50,
                                       "exclude_patterns": ["agent-*"]}))
        reloaded = cc.CollectorConfig(self.config_path)
        self.assertTrue(reloaded["daemon_enabled"])
        self.assertEqual(reloaded["max_file_size_mb"], 50)
        self.assertEqual(reloaded["exclude_patterns"], ["agent-*"])
        self.assertEqual(reloaded["daemon_debounce_seconds"], 5.0)
        self.assertEqual(list(self.root.glob(".claude-collector-*")), [])

    def test_update_rejects_unknown_keys_and_invalid_values(self):
        config = cc.CollectorConfig(self.config_path)
        for bad in ({}, None, [], "enabled", {"nope": 1}, {"daemon_enabled": "yes"},
                    {"daemon_poll_seconds": 0.01}, {"max_file_size_mb": -1},
                    {"exclude_patterns": "agent-*"}, {"enabled": 1}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                config.update(bad)
        self.assertFalse(self.config_path.exists())
        self.assertFalse(config["daemon_enabled"])

    def test_update_rolls_back_when_save_fails(self):
        config = cc.CollectorConfig(self.config_path)
        with patch.object(cc.CollectorConfig, "save", return_value=False):
            self.assertFalse(config.update({"daemon_enabled": True}))
        self.assertFalse(config["daemon_enabled"])
        self.assertFalse(self.config_path.exists())

    def test_diagnose_reports_daemon_settings(self):
        self.config_path.write_text(json.dumps({
            "daemon_enabled": True, "daemon_debounce_seconds": 3.0,
            "daemon_poll_seconds": 1.0, "daemon_interval_seconds": 60.0,
        }), encoding="utf-8")
        config = cc.CollectorConfig(self.config_path)
        report = cc.DiagnosticReport(self.claude_dir, self.history_path, config).generate()
        self.assertTrue(report["configuration"]["daemon_enabled"])
        self.assertEqual(report["configuration"]["daemon_debounce_seconds"], 3.0)
        self.assertEqual(report["configuration"]["daemon_poll_seconds"], 1.0)
        self.assertEqual(report["configuration"]["daemon_interval_seconds"], 60.0)


class CliTests(DaemonTestCase):
    def test_collector_main_delegates_daemon_flag(self):
        with patch.object(cd, "main", return_value=7) as daemon_main:
            with patch.object(sys, "argv", [
                "claude_collector.py", "--daemon", "--verbose",
                "--claude-dir", str(self.claude_dir),
                "--history", str(self.history_path),
                "--config", str(self.config_path),
            ]):
                self.assertEqual(cc.main(), 7)
        argv = daemon_main.call_args.args[0]
        self.assertIn("--claude-dir", argv)
        self.assertIn(str(self.claude_dir), argv)
        self.assertIn("--history", argv)
        self.assertIn(str(self.history_path), argv)
        self.assertIn("--config", argv)
        self.assertIn(str(self.config_path), argv)
        self.assertIn("--verbose", argv)

    def test_daemon_main_once_collects_and_exits(self):
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        with patch.object(cd, "setup_logging"):
            code = cd.main(["--once", "--claude-dir", str(self.claude_dir),
                            "--history", str(self.history_path), "--config", str(self.config_path)])
        self.assertEqual(code, 0)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)
        self.assertEqual(cd.read_status(self.status_path)["collect_count"], 1)

    def test_daemon_main_once_returns_error_when_collector_disabled(self):
        self.config_path.write_text(json.dumps({"enabled": False}), encoding="utf-8")
        with patch.object(cd, "setup_logging"):
            code = cd.main(["--once", "--claude-dir", str(self.claude_dir),
                            "--history", str(self.history_path), "--config", str(self.config_path)])
        self.assertEqual(code, 1)
        self.assertFalse(self.history_path.exists())

    def test_daemon_main_status_prints_json(self):
        status = cd.read_status(self.status_path)
        with patch.object(cd, "read_status", return_value=status) as read:
            with patch("sys.stdout") as stdout:
                self.assertEqual(cd.main(["--status"]), 0)
        read.assert_called_once()
        printed = "".join(call.args[0] for call in stdout.write.call_args_list)
        self.assertEqual(json.loads(printed), status)

    def test_setup_logging_writes_rotating_log_next_to_history(self):
        import logging
        import logging.handlers
        root = logging.getLogger()
        before = list(root.handlers)
        level = root.level
        self.addCleanup(lambda: (root.setLevel(level), root.handlers[:] == before or
                                 (root.handlers.clear(), root.handlers.extend(before))))
        for kwargs, directory in (({}, self.root / "default"), ({"log_dir": self.root / "custom"}, self.root / "custom")):
            directory.mkdir(parents=True, exist_ok=True)
            with patch.object(cc, "HISTORY_PATH", self.root / "default" / "history.json"):
                cd.setup_logging(False, **kwargs)
                log_path = directory / cd.DAEMON_LOG_NAME
                self.assertTrue(log_path.exists())
                added = [h for h in root.handlers if h not in before]
                self.assertTrue(any(isinstance(h, logging.handlers.RotatingFileHandler) for h in added))
                for handler in added:
                    handler.close()
                    root.removeHandler(handler)

    def test_main_writes_log_next_to_the_history_it_was_given(self):
        import logging
        root = logging.getLogger()
        before = list(root.handlers)
        self.addCleanup(lambda: (root.handlers.clear(), root.handlers.extend(before)))
        write_jsonl(self.session(), [assistant_event("2026-12-21T10:00:00Z")])
        self.assertEqual(cd.main(["--once", "--claude-dir", str(self.claude_dir),
                                  "--history", str(self.history_path), "--config", str(self.config_path)]), 0)
        self.assertTrue((self.root / cd.DAEMON_LOG_NAME).exists())


class DashboardEndpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.claude_dir = self.root / "claude"
        (self.claude_dir / "projects").mkdir(parents=True)
        self.history_path = self.root / "history.json"
        self.config_path = self.root / "claude-collector.json"
        for name, value in (("CLAUDE_DIR", self.claude_dir), ("HISTORY_PATH", self.history_path),
                            ("CONFIG_PATH", self.config_path)):
            patcher = patch.object(cc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.settings = app.DesktopSettings(self.root / "data", "http://127.0.0.1:9999", False,
                                            picker=Mock(), env={})
        self.addCleanup(lambda: self.settings.current.close())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.settings.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.server.preferences = self.settings
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, path, data=None, **override):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=4)
        try:
            headers = {"Content-Type": "application/json", "Origin": self.settings.origin,
                       "X-Settings-Token": self.settings.token, **override}
            client.request("GET" if data is None else "POST", path,
                           None if data is None else json.dumps(data), headers)
            result = client.getresponse()
            return result.status, json.load(result)
        finally:
            client.close()

    def test_status_includes_config_and_daemon(self):
        status, payload = self.request("/claude-collector/status")
        self.assertEqual(status, 200)
        self.assertEqual(payload["config"]["daemon_enabled"], False)
        self.assertEqual(payload["config"]["daemon_debounce_seconds"], 5.0)
        self.assertEqual(payload["config"]["daemon_poll_seconds"], 1.0)
        self.assertEqual(payload["config"]["daemon_interval_seconds"], 300.0)
        self.assertEqual(payload["daemon"]["state"], "stopped")
        self.assertFalse(payload["daemon"]["running"])

    def test_admin_routes_require_settings_token_and_origin(self):
        for path, data in (("/claude-collector/config", {"max_file_size_mb": 50}),
                           ("/claude-collector/daemon", {"enabled": True})):
            self.assertEqual(self.request(path, data, **{"X-Settings-Token": "bad"})[0], 403)
            self.assertEqual(self.request(path, data, Origin="https://foreign.example")[0], 403)
            self.assertEqual(self.request(path, data, Origin="null")[0], 403)
            self.assertEqual(self.request(path, data, **{"X-Settings-Token": ""})[0], 403)
        self.assertFalse(self.config_path.exists())

    def test_admin_routes_reject_when_no_settings_profile(self):
        self.server.preferences = None
        try:
            self.assertEqual(self.request("/claude-collector/config", {"max_file_size_mb": 50})[0], 403)
            self.assertEqual(self.request("/claude-collector/daemon", {"enabled": True})[0], 403)
        finally:
            self.server.preferences = self.settings
        self.assertFalse(self.config_path.exists())

    def test_config_route_validates_and_persists(self):
        for bad in ({"unknown": 1}, {"max_file_size_mb": -1}, {"max_file_size_mb": "50"},
                    {"exclude_patterns": "agent-*"}, {"enabled": "yes"}, {"daemon_enabled": True}):
            self.assertEqual(self.request("/claude-collector/config", bad)[0], 400, repr(bad))
        self.assertFalse(self.config_path.exists())

        status, payload = self.request("/claude-collector/config", {
            "enabled": True, "max_file_size_mb": 50, "exclude_patterns": ["agent-*"],
        })
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["config"]["max_file_size_mb"], 50)
        self.assertEqual(payload["config"]["exclude_patterns"], ["agent-*"])
        self.assertFalse(payload["config"]["daemon_enabled"])
        reloaded = cc.CollectorConfig(self.config_path)
        self.assertEqual(reloaded["max_file_size_mb"], 50)
        self.assertEqual(reloaded["exclude_patterns"], ["agent-*"])

    def test_daemon_route_rejects_malformed_payloads(self):
        for bad in ({}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None},
                    {"enabled": True, "extra": 1}, {"enabled": False, "debounce": 1}):
            self.assertEqual(self.request("/claude-collector/daemon", bad)[0], 400, repr(bad))
        self.assertFalse(self.config_path.exists())

    def test_daemon_route_enable_persists_and_spawns_watcher(self):
        with patch.object(app.subprocess, "Popen") as popen:
            status, payload = self.request("/claude-collector/daemon", {"enabled": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["config"]["daemon_enabled"])
        self.assertTrue(cc.CollectorConfig(self.config_path)["daemon_enabled"])
        popen.assert_called_once()
        command = popen.call_args.args[0]
        self.assertEqual(command[0], sys.executable)
        self.assertTrue(command[1].endswith("claude_daemon.py"))
        self.assertIn("--managed", command)
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_daemon_route_does_not_spawn_when_already_running(self):
        with patch.object(app.subprocess, "Popen") as popen, \
                patch.object(cd, "daemon_running", return_value=True):
            status, payload = self.request("/claude-collector/daemon", {"enabled": True})
        self.assertEqual(status, 200)
        popen.assert_not_called()
        self.assertIsNone(payload["daemon"]["pid"])

    def test_daemon_route_disable_requests_stop_and_persists(self):
        with patch.object(cd, "daemon_running", return_value=True):
            status, payload = self.request("/claude-collector/daemon", {"enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(payload["config"]["daemon_enabled"])
        self.assertFalse(cc.CollectorConfig(self.config_path)["daemon_enabled"])
        self.assertTrue((self.root / cd.DAEMON_STOP_NAME).exists())

    def test_daemon_route_disable_without_running_watcher_writes_no_stop_file(self):
        status, payload = self.request("/claude-collector/daemon", {"enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(payload["config"]["daemon_enabled"])
        self.assertFalse((self.root / cd.DAEMON_STOP_NAME).exists())

    def test_daemon_route_reports_save_failure(self):
        with patch.object(cc.CollectorConfig, "save", return_value=False):
            status, payload = self.request("/claude-collector/daemon", {"enabled": True})
        self.assertEqual(status, 503)
        self.assertIn("error", payload)
        self.assertFalse(cc.CollectorConfig(self.config_path)["daemon_enabled"])

    def test_daemon_route_reports_spawn_failure(self):
        with patch.object(app.subprocess, "Popen", side_effect=OSError("spawn failed")):
            status, payload = self.request("/claude-collector/daemon", {"enabled": True})
        self.assertEqual(status, 500)
        self.assertIn("error", payload)

    def test_diagnose_includes_daemon_status(self):
        status, payload = self.request("/claude-collector/diagnose")
        self.assertEqual(status, 200)
        self.assertEqual(payload["daemon"]["state"], "stopped")
        self.assertIn("configuration", payload)
        self.assertIn("daemon_enabled", payload["configuration"])


if __name__ == "__main__":
    unittest.main()
