"""Frameless desktop host for the unified AI usage panel.

Replaces the Edge ``--app`` window. Edge paints its own caption bar and DWM
cannot dye it, so the panel always carried a light grey title strip. A
pywebview window has no non-client area at all: the page starts at pixel 0.

Launched detached by launch.pyw. The dashboard service stays a separate
process, so this host can be closed or crash without losing the data feed.
"""
import ctypes
import json
import os
import threading
from ctypes import wintypes

import webview

APP = os.path.dirname(os.path.abspath(__file__))
POS_FILE = os.path.join(APP, "widget-pos.json")
URL = "http://127.0.0.1:8765"
DEFAULT_GEOM = (650, 30, 460, 830)
TITLE = "AI 用量"
BG = "#faf7ef"

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
WS_EX_APPWINDOW = 0x40000


def _user32():
    u = ctypes.windll.user32
    # HWND args are pointer-width; without argtypes HWND_TOPMOST (-1) is passed
    # as a 32-bit int and the call fails silently on x64.
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.SetWindowPos.restype = wintypes.BOOL
    try:
        u.SetProcessDPIAware()
    except Exception:
        pass
    return u


def find_windows(title=TITLE):
    u = _user32()
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if buf.value == title:
            found.append(h)
        return True

    u.EnumWindows(cb, 0)
    return found


def already_running():
    """One panel only - a second host would stack a duplicate window."""
    return bool(find_windows())


def load_state():
    """Saved geometry plus the always-on-top preference (off by default)."""
    try:
        with open(POS_FILE, encoding="utf-8") as f:
            g = json.load(f)
        if all(k in g for k in ("x", "y", "w", "h")):
            return ((int(g["x"]), int(g["y"]), int(g["w"]), int(g["h"])),
                    bool(g.get("topmost", False)))
    except Exception:
        pass
    return DEFAULT_GEOM, False


def save_geom(x, y, w, h):
    data = {"x": int(x), "y": int(y), "w": int(w), "h": int(h)}
    try:
        with open(POS_FILE, encoding="utf-8") as f:
            old = json.load(f)
        if "topmost" in old:
            data["topmost"] = bool(old["topmost"])
    except Exception:
        pass
    try:
        with open(POS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def save_pinned(value):
    data = {}
    try:
        with open(POS_FILE, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        pass
    data["topmost"] = bool(value)
    try:
        with open(POS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


(X, Y, W, H), PINNED = load_state()

# No js_api on purpose. Exposing a Python bridge to the page makes pywebview's
# WinForms message loop wedge within seconds: the window stops pumping messages
# ("(Not Responding)") while DWM keeps showing the last painted frame, so it
# looks alive but ignores every click. The page already falls back to the
# dashboard's /move, /pin and /close endpoints when window.pywebview.api is
# absent, and those do the same Win32 calls from another process.


def polish(pinned):
    """No taskbar button; keep the saved on-top preference (default: off)."""
    u = _user32()
    for hwnd in find_windows():
        ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
        want = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if want != ex:
            u.SetWindowLongW(hwnd, GWL_EXSTYLE, want)
        u.SetWindowPos(hwnd, wintypes.HWND(-1 if pinned else -2), 0, 0, 0, 0,
                       0x0001 | 0x0002 | 0x0020 | 0x0040)  # NOSIZE|NOMOVE|FRAMECHANGED|SHOW


def resize_window(w, h):
    """Resize through Win32, not window.resize().

    pywebview properties/methods talk to the WinForms thread; calling them from
    a worker thread deadlocks the GUI loop (the window goes "(Not Responding)"
    while DWM keeps showing the last painted frame). SetWindowPos is safe to
    call from anywhere.
    """
    u = _user32()
    for hwnd in find_windows():
        u.SetWindowPos(hwnd, None, 0, 0, int(w), int(h),
                       0x0002 | 0x0004)  # SWP_NOMOVE | SWP_NOZORDER


def first_polish():
    # the HWND shows up a moment after create_window(); retry briefly
    for _ in range(40):
        threading.Event().wait(0.25)
        if find_windows():
            polish(PINNED)
            # create_window() silently subtracts a (hidden) frame - 460x830 came
            # out as 444x791, so set the real size once here.
            resize_window(W, H)
            return


# NOTE: no worker thread touches win.x / win.y and no js_api is exposed - both
# wedge pywebview's WinForms loop (see the comment near PINNED).


def hotkey_close():
    """Ctrl+Alt+W closes the panel from anywhere.

    The page's own x button is unreachable whenever a fullscreen window covers
    the panel, and it dies with the page if a script error slips in. A global
    hotkey is handled by this process directly, so it keeps working in both
    cases. If the window refuses to go (wedged message loop) the host exits
    hard instead of lingering invisibly.
    """
    u = _user32()
    MOD_ALT, MOD_CONTROL = 0x0001, 0x0002
    MOD_NOREPEAT = 0x4000
    if not u.RegisterHotKey(None, 1, MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, 0x57):  # W
        return  # already taken by something else - stay quiet
    msg = wintypes.MSG()
    hit = False
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == 0x0312 and msg.wParam == 1:  # WM_HOTKEY, id 1
            hit = True
            break
    if not hit:
        return  # loop died (error / WM_QUIT) - never close on that alone
    for hwnd in find_windows():
        u.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        break
    threading.Event().wait(2.0)
    os._exit(0)


if already_running():
    raise SystemExit(0)

win = webview.create_window(
    TITLE,
    URL,
    width=W,
    height=H,
    x=X,
    y=Y,
    frameless=True,     # no caption, no border - the real widget look
    on_top=PINNED,      # off by default: it lives on the desktop, not above it
    resizable=False,
    easy_drag=False,    # dragging handled by the page's grab bar
    background_color=BG,
)

threading.Thread(target=first_polish, daemon=True).start()
threading.Thread(target=hotkey_close, daemon=True).start()

webview.start(debug=False)
