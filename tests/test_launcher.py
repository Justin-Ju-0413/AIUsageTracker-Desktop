import io
import os
import runpy
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


class LauncherTests(unittest.TestCase):
    def test_collector_startup_paths(self):
        path = Path(__file__).resolve().parents[1] / "overlay" / "launch.pyw"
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
                        "port_open": lambda _: True,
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
