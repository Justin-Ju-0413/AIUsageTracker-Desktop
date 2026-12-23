"""Detached launcher for the unified AI usage panel.

Starts, fully detached from any calling shell:
  1. AIUsageTracker Monitor   provides quota data on :5000
  2. Dashboard service        merges quotas + local token logs on :8765
  3. pywebview or Edge        renders the merged panel in a desktop window
  4. TokenUsageWidget         updates the local token history, if installed

Proxy env vars are stripped so Codex queries use the system proxy setting.
"""
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from importlib.util import find_spec
from pathlib import Path

from monitor_backup import install_monitor_archive

APP = os.path.dirname(os.path.abspath(__file__))
LOCAL_DATA = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
ROAMING_DATA = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
MONITOR = os.path.join(APP, "Monitor", "AIUsageTracker.Monitor.exe")
DASHBOARD = os.path.join(APP, "dashboard.py")
EDGE = os.path.join(
    os.environ.get("ProgramFiles(x86)") or os.environ.get("ProgramFiles") or r"C:\Program Files (x86)",
    "Microsoft", "Edge", "Application", "msedge.exe",
)
EDGE_PROFILE = os.path.join(APP, "edge-profile")
PYTHONW = sys.executable
USER_DOTNET = os.path.join(LOCAL_DATA, "dotnet")

WIDGET_OVERRIDE = os.environ.get("AI_USAGE_TRACKER_COLLECTOR")
WIDGET = WIDGET_OVERRIDE or os.path.join(
    LOCAL_DATA, "Programs", "TokenUsageWidget", "token-usage-widget.exe"
)
WIDGET_LAUNCHER = os.path.join(
    ROAMING_DATA, "token-usage-widget", "codex-sync", "StartTokenMonitor.exe",
)
WIDGET_HOST = os.path.join(APP, "widget_host.py")
WIDGET_PY = os.environ.get("AI_USAGE_TRACKER_WIDGET_PYTHON")
if not WIDGET_PY and find_spec("webview") is not None:
    WIDGET_PY = PYTHONW
CLAUDE_COLLECTOR = os.path.join(APP, "claude_collector.py")
CLAUDE_DAEMON = os.path.join(APP, "claude_daemon.py")
DASHBOARD_URL = "http://127.0.0.1:8765"
DASHBOARD_GEOM = (650, 70, 460, 790)

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
FLAGS = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

PROXY_KEYS = (
    "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
    "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
)


def clean_env():
    env = os.environ.copy()
    for k in PROXY_KEYS:
        env.pop(k, None)
    return env


def spawn(exe, cwd, env, extra=None):
    cmd = [exe] + list(extra or [])
    return subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        creationflags=FLAGS,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def port_open(port, timeout=0.5):
    """True if something is already listening on 127.0.0.1:port."""
    import socket

    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def process_running(exe_name):
    """True if a process with this image name is up (case-insensitive)."""
    out = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq " + exe_name, "/FO", "CSV", "/NH"],
        capture_output=True, text=True, errors="ignore",
    ).stdout or ""
    return exe_name.lower() in out.lower()


def pin_window(title_prefix, geom, wait=5.0):
    """Move a top-level window to a fixed on-screen box (physical pixels)."""
    time.sleep(wait)
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    try:
        u.SetProcessDPIAware()
    except Exception:
        pass

    prefixes = (title_prefix,) if isinstance(title_prefix, str) else tuple(title_prefix)
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if u.IsWindowVisible(h) and any(buf.value.startswith(p) for p in prefixes):
            found.append(h)
        return True

    u.EnumWindows(cb, 0)
    if not found:
        print("window not found:", prefixes)
        return False
    x, y, w, h = geom
    u.SetWindowPos(found[0], 0, x, y, w, h, 0x0040)  # SWP_SHOWWINDOW
    print("pinned", prefixes, geom)
    return True


def make_widget(title_prefix, geom, wait=8.0, radius=14, crop_top=32):
    """Turn the Edge app window into a frameless desktop widget.

    Edge draws its own caption, so WS_CAPTION tricks and DWM dyes are both
    unreliable. SetWindowRgn is neither: it clips the window's visible region
    at the Win32 level, so the caption band simply ceases to exist - clicks
    there fall through, nothing is drawn. geom = final on-screen page area;
    the Edge window is created (crop_top + geom.h) tall at y - crop_top.
    """
    # poll for the window: a cold Edge start can easily take over 30 s
    time.sleep(wait)
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    gdi = ctypes.windll.gdi32
    # HWND arguments are pointer-width: without argtypes ctypes passes -1
    # (HWND_TOPMOST) as a 32-bit int, which fails silently on x64 and leaves the
    # panel not actually topmost.
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.SetWindowPos.restype = wintypes.BOOL
    try:
        u.SetProcessDPIAware()
    except Exception:
        pass

    prefixes = (title_prefix,) if isinstance(title_prefix, str) else tuple(title_prefix)
    found = []
    rect = wintypes.RECT()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(h, cls, 256)
        if cls.value != "Chrome_WidgetWin_1":
            return True
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if u.IsWindowVisible(h) and any(buf.value.startswith(p) for p in prefixes):
            found.append(h)
        return True

    deadline = time.time() + 90
    while not found and time.time() < deadline:
        u.EnumWindows(cb, 0)
        if not found:
            time.sleep(2)
    if not found:
        print("widget window not found:", prefixes)
        return False

    hwnd = found[0]
    GWL_EXSTYLE = -20
    WS_EX_APPWINDOW = 0x00040000
    WS_EX_TOOLWINDOW = 0x00000080

    # off the taskbar (a widget should not claim app status)
    ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
    ex = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
    u.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)

    # dye the caption/border into the page background (#0d0f14).
    # Works on the untouched Edge window; after stripping WS_CAPTION it is
    # silently ignored, so keep the styles as Edge created them.
    dwm = ctypes.windll.dwmapi
    bg = ctypes.c_uint32(0x00140F0D)   # COLORREF 0x00BBGGRR
    fg = ctypes.c_uint32(0x00A7938B)   # dim text
    for attr, color in ((35, bg), (34, bg), (36, fg)):  # caption, border, caption text
        dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(color), 4)

    # pin on top, then round the widget corners.
    # NOTE: do NOT clip the caption band away with a partial rgn - Chromium
    # fails to render the page entirely (grey screen) with a top-clipped rgn.
    x, y, _w, _h = geom
    u.SetWindowPos(hwnd, -1, x, y - crop_top, 0, 0, 0x0001 | 0x0002 | 0x0040)  # HWND_TOPMOST  # NOSIZE|NOMOVE|SHOW|TOPMOST
    u.GetWindowRect(hwnd, ctypes.byref(rect))
    ww, hh = rect.right - rect.left, rect.bottom - rect.top
    rgn = gdi.CreateRoundRectRgn(0, 0, ww + 1, hh + 1, radius, radius)
    if rgn:
        u.SetWindowRgn(hwnd, rgn, True)

    u.GetWindowRect(hwnd, ctypes.byref(rect))
    print("widget at", (rect.left, rect.top, rect.right, rect.bottom), "size", (ww, hh))
    return True


def hide_window(title_prefix, wait=6.0):
    """Hide a window but keep its process alive (collector-only mode)."""
    time.sleep(wait)
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    prefixes = (title_prefix,) if isinstance(title_prefix, str) else tuple(title_prefix)
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, l):
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if any(buf.value.startswith(p) for p in prefixes):
            found.append(h)
        return True

    u.EnumWindows(cb, 0)
    for h in found:
        u.ShowWindow(h, 0)  # SW_HIDE
    print("hidden windows:", len(found), prefixes)
    return bool(found)


def window_exists(prefix, timeout=0.0):
    """Poll for a top-level window whose title starts with prefix."""
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    deadline = time.time() + timeout

    while True:
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(h, _l):
            if u.IsWindowVisible(h):
                buf = ctypes.create_unicode_buffer(256)
                u.GetWindowTextW(h, buf, 256)
                if buf.value.startswith(prefix):
                    found.append(h)
            return True

        u.EnumWindows(cb, 0)
        if found:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


def start_dashboard(base):
    if not os.path.isfile(DASHBOARD):
        print("MISSING:", DASHBOARD)
        return False

    command = [PYTHONW, DASHBOARD]
    root = Path(APP)
    if sys.platform == "win32" and (root / "ota_manifest.json").is_file():
        from ota_state import UpdateStore, dashboard_command, recover

        try:
            store = UpdateStore(root)
            if not recover(store):
                return False
            command = dashboard_command(root, store.runtime(), secrets.token_urlsafe(32))
        except (ValueError, OSError, RuntimeError) as error:
            log_launcher(f"Dashboard update startup: {error}")

    if port_open(8765):
        print("dashboard already serving on 8765 - reusing it")
        return True
    if not os.path.isfile(command[0]):
        print("MISSING:", command[0])
        return False
    print("dashboard pid=", spawn(command[0], APP, base, command[1:]).pid)
    time.sleep(3)
    return True


def start_panel(base):
    """Dashboard service + a frameless panel window."""
    if not start_dashboard(base):
        return
    if window_exists("AI 用量", timeout=0):
        print("panel already open - nothing to do")
        return

    # 1) pywebview host: a window with no non-client area at all, so the panel
    #    starts at pixel 0 (the Edge --app window always kept a caption strip
    #    that Edge paints itself and DWM cannot dye).
    if WIDGET_PY and os.path.isfile(WIDGET_HOST) and os.path.isfile(WIDGET_PY):
        print("widget host pid=", spawn(WIDGET_PY, APP, base, [WIDGET_HOST]).pid)
        if window_exists("AI 用量", timeout=20.0):
            print("panel ready (pywebview)")
            return
        print("pywebview host produced no window; falling back to Edge")
    else:
        print("pywebview host unavailable; falling back to Edge")

    # 2) fallback: Edge --app window shaped by make_widget
    if not os.path.isfile(EDGE):
        print("MISSING:", EDGE)
        return

    # A profile left behind by a killed instance restores as a blank page,
    # so always start the panel from a clean one.
    import shutil

    shutil.rmtree(EDGE_PROFILE, ignore_errors=True)

    cap = 40  # caption band that gets clipped away by make_widget
    x, y, w, h = DASHBOARD_GEOM
    args = [
        "--app=" + DASHBOARD_URL,
        "--window-size=%d,%d" % (w, h + cap),
        "--window-position=%d,%d" % (x, y - cap),
        "--user-data-dir=" + EDGE_PROFILE,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--force-dark-mode",
        "--disable-features=msEdgeFirstRunExperience,msEdgeSidebarV2",
    ]
    print("edge pid=", spawn(EDGE, APP, base, args).pid)
    make_widget(("AI 用量", "127.0.0.1"), DASHBOARD_GEOM, wait=14.0)


def monitor_database():
    """Match the upstream Monitor's Windows LocalApplicationData known folder."""
    if sys.platform != "win32":
        return Path(LOCAL_DATA) / "AIUsageTracker" / "usage.db"

    import ctypes

    local_data = ctypes.create_unicode_buffer(260)
    # CSIDL_LOCAL_APPDATA maps to the same known folder used by .NET.
    result = ctypes.windll.shell32.SHGetFolderPathW(None, 0x001C, None, 0, local_data)
    if result != 0 or not local_data.value:
        raise OSError(f"Cannot resolve Monitor LocalApplicationData (HRESULT {result:#x})")
    return Path(local_data.value) / "AIUsageTracker" / "usage.db"


def log_launcher(message):
    print(message)
    try:
        with (Path(APP) / "dashboard.log").open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%m-%d %H:%M:%S')}  {message}\n")
    except OSError:
        pass


def log_monitor_archive_error(error):
    log_launcher(f"Monitor quota archive: {error}")


def wait_for_monitor_archive(database, process):
    # A fresh profile has no samples to lose. Wait for Monitor to create its own schema.
    deadline = time.monotonic() + 15
    last_lock_error = None
    while time.monotonic() < deadline:
        try:
            if install_monitor_archive(database):
                return
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            last_lock_error = error
        if process is not None and process.poll() is not None:
            break
        time.sleep(0.2)
    raise OSError("Monitor did not initialize the provider_history archive") from last_lock_error


def start_monitor(base):
    running = port_open(5000)
    if not running and not os.path.isfile(MONITOR):
        print("MISSING:", MONITOR)
        return False

    try:
        database = monitor_database()
        archive_ready = install_monitor_archive(database)
    except (OSError, sqlite3.Error, ValueError) as error:
        log_monitor_archive_error(error)
        # Starting against an existing database after this failure could prune unarchived rows.
        return False

    process = None
    if running:
        print("monitor already listening on 5000 - reusing it")
    else:
        env_m = base.copy()
        if os.path.isdir(USER_DOTNET):
            env_m.setdefault("DOTNET_ROOT", USER_DOTNET)
        process = spawn(MONITOR, os.path.dirname(MONITOR), env_m)
        print("monitor pid=", process.pid)

    if archive_ready:
        return True

    try:
        wait_for_monitor_archive(database, process)
    except (OSError, sqlite3.Error, ValueError) as error:
        log_monitor_archive_error(error)
        # Stop only a Monitor we just started so it cannot later prune unarchived rows.
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError as stop_error:
                log_monitor_archive_error(f"Could not stop the newly started Monitor: {stop_error}")
        return False
    return True


def claude_daemon_enabled(env=None):
    """True when claude-collector.json opts into the background watcher."""
    env = os.environ if env is None else env
    roaming = env.get("APPDATA")
    if not roaming:
        return False
    try:
        from claude_collector import CollectorConfig

        config_path = Path(roaming) / "token-usage-widget" / "claude-collector.json"
        return bool(CollectorConfig(config_path)["daemon_enabled"])
    except Exception:
        return False


def start_claude_daemon(base):
    """Start the optional Claude background watcher unless one is already up."""
    if not os.path.isfile(CLAUDE_DAEMON) or not claude_daemon_enabled(base):
        return False
    try:
        import claude_daemon

        if claude_daemon.daemon_running():
            print("Claude background watcher already running")
            return True
    except Exception:
        pass
    try:
        print("Claude background watcher pid=", spawn(PYTHONW, APP, base, [CLAUDE_DAEMON, "--managed"]).pid)
        return True
    except Exception as e:
        print(f"  Warning: could not start Claude background watcher: {e}")
        return False


def main():
    base = clean_env()

    start_monitor(base)
    start_panel(base)

    # Run Claude Code collector to sync local usage
    if os.path.isfile(CLAUDE_COLLECTOR):
        try:
            print("Running Claude Code collector...")
            result = subprocess.run(
                [PYTHONW, CLAUDE_COLLECTOR],
                capture_output=True,
                text=True,
                timeout=30,
                env=base,
            )
            if result.returncode == 0:
                # Extract summary from output
                for line in result.stdout.splitlines():
                    if '[OK]' in line:
                        print(f"  {line.strip()}")
                        break
            else:
                print(f"  Warning: collector exited with code {result.returncode}")
        except subprocess.TimeoutExpired:
            print("  Warning: collector timed out")
        except Exception as e:
            print(f"  Warning: collector failed: {e}")

    # Optional background watcher (daemon_enabled in claude-collector.json)
    start_claude_daemon(base)

    # The optional Codex launcher starts both the default widget and its sync process.
    collector_entry = WIDGET
    if not WIDGET_OVERRIDE and os.path.isfile(WIDGET_LAUNCHER):
        collector_entry = WIDGET_LAUNCHER
    if process_running(os.path.basename(WIDGET)) or (
        collector_entry != WIDGET and process_running(os.path.basename(collector_entry))
    ):
        print("collector already running - reusing it")
    elif os.path.isfile(WIDGET):
        print("collector pid=", spawn(collector_entry, os.path.dirname(collector_entry), base).pid)
        hide_window("Token 用量", wait=7.0)
    else:
        print("MISSING:", WIDGET)

    # NOTE: the Tracker.exe always-on-top card was removed at the user's
    # request — the unified Edge panel already shows the same quota data.
    # The Monitor service does the actual collection and is unaffected.

    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--monitor-only"]:
        sys.exit(0 if start_monitor(clean_env()) else 1)
    sys.exit(main())
