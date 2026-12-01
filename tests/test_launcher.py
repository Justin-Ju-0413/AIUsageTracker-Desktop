import io
import os
import runpy
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


OVERLAY = Path(__file__).resolve().parents[1] / "overlay"
sys.path.insert(0, str(OVERLAY))


class LauncherTests(unittest.TestCase):
    def test_collector_startup_paths(self):
        path = OVERLAY / "launch.pyw"
        with tempfile.TemporaryDirectory(prefix="AI Usage ") as temporary:
            root = Path(temporary)
            local, roaming = root / "Local", root / "Roaming"
            widget = local / "Programs" / "TokenUsageWidget" / "token-usage-widget.exe"
            wrapper = roaming / "token-usage-widget" / "codex-sync" / "StartTokenMonitor.exe"
            custom = root / "Custom Tools" / "CustomCollector.exe"
            cases = (
                ("use bridge", "", {widget, wrapper}, set(), wrapper),
                ("fallback", "", {widget}, set(), widget),
                ("active widget", "", {widget, wrapper}, {widget.name}, None),
                ("active bridge", "", {widget, wrapper}, {wrapper.name}, None),
                ("missing widget", "", {wrapper}, set(), None),
                ("custom wins", str(custom), {widget, wrapper, custom}, {widget.name, wrapper.name}, custom),
                ("active custom", str(custom), {widget, wrapper, custom}, {custom.name}, None),
                ("missing custom", str(custom), {widget, wrapper}, set(), None),
            )
            for label, override, files, running, expected in cases:
                with self.subTest(label=label):
                    env = {"LOCALAPPDATA": str(local), "APPDATA": str(roaming), "AI_USAGE_TRACKER_COLLECTOR": override}
                    with patch.dict(os.environ, env):
                        main = runpy.run_path(str(path))["main"]
                    spawn = Mock(return_value=SimpleNamespace(pid=42))
                    hide = Mock()
                    replacements = {
                        "clean_env": lambda: env,
                        "start_monitor": Mock(),
                        "start_panel": Mock(),
                        "process_running": lambda name: name in running,
                        "spawn": spawn,
                        "hide_window": hide,
                    }
                    with patch.dict(main.__globals__, replacements), \
                         patch("os.path.isfile", side_effect=lambda entry: Path(entry) in files), redirect_stdout(io.StringIO()):
                        self.assertEqual(main(), 0)
                    if expected is None:
                        spawn.assert_not_called()
                        hide.assert_not_called()
                    else:
                        spawn.assert_called_once_with(str(expected), str(expected.parent), env)
                        hide.assert_called_once()

    def test_existing_history_is_archived_before_launch_or_reuse(self):
        for running in (False, True):
            with self.subTest(running=running):
                monitor = runpy.run_path(str(OVERLAY / "launch.pyw"))["start_monitor"]
                path = Path("fixture.db")
                operations = Mock()
                operations.archive.return_value = True
                operations.spawn.return_value = SimpleNamespace(pid=42)
                with patch.dict(monitor.__globals__, {
                    "port_open": lambda _: running,
                    "monitor_database": lambda: path,
                    "install_monitor_archive": operations.archive,
                    "spawn": operations.spawn,
                }), patch("os.path.isfile", return_value=True), patch("os.path.isdir", return_value=False), \
                     redirect_stdout(io.StringIO()):
                    self.assertTrue(monitor({}))
                operations.archive.assert_called_once_with(path)
                if running:
                    operations.spawn.assert_not_called()
                else:
                    self.assertEqual([call[0] for call in operations.mock_calls], ["archive", "spawn"])

    def test_fresh_database_is_archived_as_soon_as_schema_exists(self):
        monitor = runpy.run_path(str(OVERLAY / "launch.pyw"))["start_monitor"]
        operations = Mock()
        lock = sqlite3.OperationalError("database is locked")
        lock.sqlite_errorcode = sqlite3.SQLITE_BUSY
        operations.archive.side_effect = [False, False, lock, True]
        operations.spawn.return_value = SimpleNamespace(pid=42, poll=lambda: None)
        with patch.dict(monitor.__globals__, {
            "port_open": lambda _: False,
            "monitor_database": lambda: Path("fixture.db"),
            "install_monitor_archive": operations.archive,
            "spawn": operations.spawn,
        }), patch("os.path.isfile", return_value=True), patch("os.path.isdir", return_value=False), \
             patch("time.sleep"), redirect_stdout(io.StringIO()):
            self.assertTrue(monitor({}))
        self.assertEqual([call[0] for call in operations.mock_calls], ["archive", "spawn", "archive", "archive", "archive"])

    def test_failed_fresh_bootstrap_stops_only_the_new_monitor(self):
        for running in (False, True):
            with self.subTest(running=running):
                monitor = runpy.run_path(str(OVERLAY / "launch.pyw"))["start_monitor"]
                process = Mock(pid=42)
                process.poll.return_value = None
                log = Mock()
                with patch.dict(monitor.__globals__, {
                    "port_open": lambda _: running,
                    "monitor_database": lambda: Path("fixture.db"),
                    "install_monitor_archive": Mock(return_value=False),
                    "wait_for_monitor_archive": Mock(side_effect=ValueError("incompatible schema")),
                    "log_monitor_archive_error": log,
                    "spawn": Mock(return_value=process),
                }), patch("os.path.isfile", return_value=True), patch("os.path.isdir", return_value=False), \
                     redirect_stdout(io.StringIO()):
                    self.assertFalse(monitor({}))
                log.assert_called_once()
                if running:
                    process.terminate.assert_not_called()
                else:
                    process.terminate.assert_called_once()

    def test_failed_archive_blocks_monitor_spawn_and_keeps_panel_available(self):
        main = runpy.run_path(str(OVERLAY / "launch.pyw"))["main"]
        error = sqlite3.OperationalError("database is locked")
        log, spawn, panel = Mock(), Mock(), Mock()
        base = {}
        with patch.dict(main.__globals__, {
            "clean_env": lambda: base,
            "port_open": lambda _: False,
            "monitor_database": lambda: Path("fixture.db"),
            "install_monitor_archive": Mock(side_effect=error),
            "log_monitor_archive_error": log,
            "start_panel": panel,
            "process_running": lambda _: True,
            "spawn": spawn,
        }), patch("os.path.isfile", return_value=True), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 0)
        log.assert_called_once_with(error)
        spawn.assert_not_called()
        panel.assert_called_once_with(base)
