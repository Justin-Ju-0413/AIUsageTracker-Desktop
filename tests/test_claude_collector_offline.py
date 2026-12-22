"""Offline unit tests for overlay/claude_collector.py using synthetic JSONL logs."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import claude_collector as cc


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


class CollectorTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.claude_dir = self.root / "claude"
        self.projects = self.claude_dir / "projects"
        self.projects.mkdir(parents=True)
        self.history_path = self.root / "history.json"
        self.config_path = self.root / "claude-collector.json"
        self.config = cc.CollectorConfig(self.config_path)

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, dry_run=False):
        return cc.ClaudeCollector(self.claude_dir, self.history_path, self.config, dry_run=dry_run).run()

    def history(self):
        with open(self.history_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def claude_day(self, day):
        return self.history()["days"].get(day, {}).get("claude-code", {})


class ParsingTests(CollectorTestCase):
    def test_token_breakdown_and_total(self):
        session = self.projects / "proj-a" / "session-1.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z", input_tokens=10,
                                              cache_creation=5, cache_read=100, output_tokens=20)])
        result = self.collect()
        self.assertEqual(result["tokens_collected"], 35)
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.claude_day("2026-12-21"), {
            "claude-opus-5-5": {"tokens": 35, "input": 15, "output": 20, "cached_input": 100},
        })

    def test_ignores_non_assistant_and_usage_less_events(self):
        session = self.projects / "proj-a" / "session-1.jsonl"
        write_jsonl(session, [
            {"type": "user", "timestamp": "2026-12-21T10:00:00Z", "message": {"usage": {"input_tokens": 99}}},
            {"type": "assistant", "timestamp": "2026-12-21T10:00:01Z", "message": {"model": "m"}},
            {"type": "assistant", "message": {"model": "m", "usage": {"input_tokens": 1}}},
            assistant_event("2026-12-21T10:00:02Z"),
        ])
        result = self.collect()
        self.assertEqual(result["tokens_collected"], 30)
        self.assertEqual(result["errors"], [])

    def test_multiple_models_and_dates(self):
        session = self.projects / "proj-a" / "session-1.jsonl"
        write_jsonl(session, [
            assistant_event("2026-12-20T23:59:59Z", model="claude-sonnet-5-5", input_tokens=1, output_tokens=1),
            assistant_event("2026-12-21T00:00:00Z", model="claude-sonnet-5-5", input_tokens=2, output_tokens=2),
            assistant_event("2026-12-21T00:00:01Z", model="claude-opus-5-5", input_tokens=3, output_tokens=3),
        ])
        self.collect()
        self.assertEqual(self.claude_day("2026-12-20")["claude-sonnet-5-5"]["tokens"], 2)
        self.assertEqual(self.claude_day("2026-12-21")["claude-sonnet-5-5"]["tokens"], 4)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 6)

    def test_malformed_line_is_reported_and_skipped(self):
        session = self.projects / "proj-a" / "session-1.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        with open(session, "w", encoding="utf-8") as f:
            f.write("{not valid json\n")
            f.write(json.dumps(assistant_event("2026-12-21T10:00:00Z")) + "\n")
        result = self.collect()
        self.assertEqual(result["tokens_collected"], 30)
        self.assertEqual(len(result["errors"]), 1)

    def test_missing_timestamp_skipped(self):
        event = assistant_event("2026-12-21T10:00:00Z")
        del event["timestamp"]
        write_jsonl(self.projects / "p" / "s.jsonl", [event])
        result = self.collect()
        self.assertEqual(result["tokens_collected"], 0)

    def test_subagent_logs_are_collected(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        write_jsonl(self.projects / "p" / "s" / "subagents" / "agent-1.jsonl",
                    [assistant_event("2026-12-21T10:05:00Z")])
        result = self.collect()
        self.assertEqual(result["files_processed"], 2)
        self.assertEqual(result["tokens_collected"], 60)


class IncrementalTests(CollectorTestCase):
    def test_second_run_accumulates_appended_events(self):
        session = self.projects / "p" / "s.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z", input_tokens=10, output_tokens=20)])
        first = self.collect()
        self.assertEqual(first["tokens_collected"], 30)

        time.sleep(0.05)
        append_jsonl(session, [assistant_event("2026-12-21T11:00:00Z", input_tokens=1, output_tokens=2)])
        second = self.collect()
        self.assertEqual(second["files_processed"], 1)
        self.assertEqual(second["tokens_collected"], 3)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"],
                         {"tokens": 33, "input": 11, "output": 22, "cached_input": 0})

    def test_unchanged_file_is_skipped(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        second = self.collect()
        self.assertEqual(second["files_processed"], 0)
        self.assertEqual(second["files_skipped"], 1)
        self.assertEqual(second["tokens_collected"], 0)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)

    def test_new_file_adds_to_existing_day(self):
        write_jsonl(self.projects / "p" / "a.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        write_jsonl(self.projects / "p" / "b.jsonl", [assistant_event("2026-12-21T10:01:00Z", output_tokens=5)])
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 45)

    def test_reset_offsets_rebuilds_without_double_count(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        history = self.history()
        del history["fileOffsets"]["claude-code"]
        self.history_path.write_text(json.dumps(history), encoding="utf-8")
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)

    def test_rotated_file_triggers_full_rebuild_without_double_count(self):
        session = self.projects / "p" / "s.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        # Simulate truncation/rotation: shorter file with new content
        write_jsonl(session, [assistant_event("2026-12-22T10:00:00Z", output_tokens=7)])
        os.utime(session, (time.time() + 5, time.time() + 5))
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 30)
        self.assertEqual(self.claude_day("2026-12-22")["claude-opus-5-5"]["tokens"], 17)

    def test_same_day_rotation_replaces_instead_of_double_counting(self):
        session = self.projects / "p" / "s.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        # Rewrite the same day with a different event; the old event is gone
        write_jsonl(session, [assistant_event("2026-12-21T11:00:00Z", output_tokens=7)])
        os.utime(session, (time.time() + 5, time.time() + 5))
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"],
                         {"tokens": 17, "input": 10, "output": 7, "cached_input": 0})

    def test_rotation_rebuild_includes_unchanged_files(self):
        rotated = self.projects / "p" / "a.jsonl"
        steady = self.projects / "p" / "b.jsonl"
        write_jsonl(rotated, [assistant_event("2026-12-21T10:00:00Z")])
        write_jsonl(steady, [assistant_event("2026-12-21T10:01:00Z", input_tokens=20, output_tokens=20)])
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 70)
        # Rotate only a.jsonl; b.jsonl is unchanged and normally skipped
        write_jsonl(rotated, [assistant_event("2026-12-22T10:00:00Z", output_tokens=7)])
        os.utime(rotated, (time.time() + 5, time.time() + 5))
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 40)
        self.assertEqual(self.claude_day("2026-12-22")["claude-opus-5-5"]["tokens"], 17)

    def test_truncated_file_with_old_mtime_is_still_rescanned(self):
        session = self.projects / "p" / "s.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        write_jsonl(session, [assistant_event("2026-12-21T11:00:00Z", output_tokens=7)])
        os.utime(session, (time.time() - 3600, time.time() - 3600))
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 17)

    def test_offset_eviction_does_not_recount_existing_files(self):
        for i in range(4):
            write_jsonl(self.projects / "p" / f"s{i}.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.config.config["max_offset_entries"] = 2
        for _ in range(3):
            self.collect()
            self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 120)
        self.assertEqual(len(self.history()["fileOffsets"]["claude-code"]), 4)

    def test_offset_cleanup_prunes_deleted_files(self):
        sessions = []
        for i in range(4):
            session = self.projects / "p" / f"s{i}.jsonl"
            write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
            sessions.append(session)
        self.config.config["max_offset_entries"] = 2
        self.collect()
        sessions[0].unlink()
        sessions[1].unlink()
        append_jsonl(sessions[2], [assistant_event("2026-12-21T11:00:00Z", input_tokens=1, output_tokens=1)])
        os.utime(sessions[2], (time.time() + 5, time.time() + 5))
        self.collect()
        offsets = self.history()["fileOffsets"]["claude-code"]
        self.assertEqual(len(offsets), 2)
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 122)

    def test_legacy_integer_offset_format_supported(self):
        session = self.projects / "p" / "s.jsonl"
        write_jsonl(session, [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        history = self.history()
        offsets = history["fileOffsets"]["claude-code"]
        for key, value in list(offsets.items()):
            offsets[key] = value["offset"]
        self.history_path.write_text(json.dumps(history), encoding="utf-8")
        time.sleep(0.05)
        append_jsonl(session, [assistant_event("2026-12-21T11:00:00Z", input_tokens=1, output_tokens=1)])
        self.collect()
        self.assertEqual(self.claude_day("2026-12-21")["claude-opus-5-5"]["tokens"], 32)

    def test_dry_run_does_not_write(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        result = self.collect(dry_run=True)
        self.assertEqual(result["tokens_collected"], 30)
        self.assertFalse(self.history_path.exists())


class ConfigAndHistoryTests(CollectorTestCase):
    def test_exclude_patterns(self):
        write_jsonl(self.projects / "p" / "keep.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        write_jsonl(self.projects / "p" / "agent-1.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.config.config["exclude_patterns"] = ["agent-*"]
        result = self.collect()
        self.assertEqual(result["files_processed"], 1)
        self.assertEqual(result["tokens_collected"], 30)

    def test_max_file_size_skips_large_files(self):
        write_jsonl(self.projects / "p" / "big.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.config.config["max_file_size_mb"] = 0.0001
        result = self.collect()
        self.assertEqual(result["files_processed"], 0)

    def test_invalid_config_file_falls_back_to_defaults(self):
        self.config_path.write_text("{broken", encoding="utf-8")
        cfg = cc.CollectorConfig(self.config_path)
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["exclude_patterns"], [])

    def test_invalid_config_values_fall_back_to_defaults(self):
        self.config_path.write_text(json.dumps({"enabled": "yes"}), encoding="utf-8")
        cfg = cc.CollectorConfig(self.config_path)
        self.assertTrue(cfg["enabled"])
        self.config_path.write_text(json.dumps({"max_file_size_mb": -1}), encoding="utf-8")
        self.assertEqual(cc.CollectorConfig(self.config_path)["max_file_size_mb"], 100)

    def test_config_save_roundtrip(self):
        self.config.config["exclude_patterns"] = ["**/scratch-*"]
        self.config.save()
        reloaded = cc.CollectorConfig(self.config_path)
        self.assertEqual(reloaded["exclude_patterns"], ["**/scratch-*"])

    def test_merge_preserves_other_sources_and_offsets(self):
        self.history_path.write_text(json.dumps({
            "days": {"2026-12-21": {"codex": {"gpt-5": {"tokens": 999}}, "claude-code": {
                "claude-opus-5-5": {"tokens": 100, "input": 50, "output": 50, "cached_input": 0}}}},
            "fileOffsets": {"codex": {"feed.jsonl": 42}},
            "lastUpdated": 1,
        }), encoding="utf-8")
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        history = self.history()
        self.assertEqual(history["days"]["2026-12-21"]["codex"]["gpt-5"]["tokens"], 999)
        self.assertEqual(history["fileOffsets"]["codex"], {"feed.jsonl": 42})
        self.assertGreater(history["lastUpdated"], 1)

    def test_missing_history_file_is_created(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.collect()
        self.assertTrue(self.history_path.exists())
        self.assertIn("claude-code", self.history()["fileOffsets"])

    def test_corrupt_history_does_not_crash(self):
        self.history_path.write_text("{not json", encoding="utf-8")
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        result = self.collect()
        self.assertEqual(result["tokens_collected"], 30)

    def test_empty_projects_dir(self):
        result = self.collect()
        self.assertEqual(result["files_processed"], 0)
        self.assertEqual(result["tokens_collected"], 0)

    def test_missing_claude_dir(self):
        self.claude_dir = self.root / "does-not-exist"
        result = self.collect()
        self.assertEqual(result["files_processed"], 0)

    def test_negative_tokens_warn_but_do_not_crash(self):
        write_jsonl(self.projects / "p" / "s.jsonl",
                    [assistant_event("2026-12-21T10:00:00Z", input_tokens=-5, output_tokens=1)])
        with self.assertLogs("claude_collector", level="WARNING"):
            self.collect()

    def test_offset_cleanup_never_evicts_existing_files(self):
        # Offsets for existing files are dedup state; evicting them would make
        # the next run re-count those files. Only deleted files are pruned.
        for i in range(4):
            write_jsonl(self.projects / "p" / f"s{i}.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        self.config.config["max_offset_entries"] = 2
        with self.assertLogs("claude_collector", level="WARNING") as logs:
            self.collect()
        self.assertEqual(len(self.history()["fileOffsets"]["claude-code"]), 4)
        self.assertTrue(any("max_offset_entries" in line for line in logs.output))


class DiagnosticTests(CollectorTestCase):
    def test_diagnose_reports_missing_directory(self):
        report = cc.DiagnosticReport(self.root / "nope", self.history_path, self.config).generate()
        self.assertFalse(report["claude_directory"]["exists"])
        self.assertTrue(report["recommendations"])

    def test_diagnose_counts_files_and_corruption(self):
        write_jsonl(self.projects / "p" / "s.jsonl", [assistant_event("2026-12-21T10:00:00Z")])
        bad = self.projects / "p" / "bad.jsonl"
        bad.write_text("not json at all\n", encoding="utf-8")
        report = cc.DiagnosticReport(self.claude_dir, self.history_path, self.config).generate()
        self.assertEqual(report["session_files"]["total_files"], 2)
        self.assertEqual(report["session_files"]["corrupted_files"], 1)


if __name__ == "__main__":
    unittest.main()
