"""Unified AI usage dashboard.

Merges two local data sources into one compact panel:
  * AIUsageTracker Monitor API (quotas: Codex 5h / weekly, DeepSeek balance, ...)
  * token-usage-widget history.json (token counts per source/model, incl. WorkBuddy)

Serves a static HTML shell plus /data.json and /analytics.json on 127.0.0.1:8765.
Run it detached; it keeps itself alive and refreshes the feed on every request.
"""
import json
import math
import os
import sys
import threading
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROAMING_DATA = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
HISTORY = os.environ.get("AI_USAGE_TRACKER_HISTORY") or os.path.join(
    ROAMING_DATA, "token-usage-widget", "history.json"
)
API_URL = "http://localhost:5000/api/usage/grouped"
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
LOGO_PATH = os.path.join(os.path.dirname(HTML_PATH), "logo.png")
PORT = 8765
ANALYTICS_DAYS = 30

SOURCE_NAMES = {
    "workbuddy-cn": "WorkBuddy",
    "workbuddy": "WorkBuddy",
    "codex": "Codex",
    "zcode": "ZCode",
    "dsh": "DeepSeek Harness",
    "claude-code": "Claude Code",
    "antigravity": "Antigravity",
}

SOURCE_COLORS = {
    "WorkBuddy": "#4c8dff",
    "Codex": "#35c46a",
    "ZCode": "#c084fc",
    "DeepSeek Harness": "#f0a13a",
}

# The same model shows up under different names depending on which client
# reported it (WorkBuddy vs DeepSeek Harness vs casing differences).
# Collapse them onto one canonical name so the panel counts each model once.
MODEL_ALIASES = {
    "deepseek-v4.1-flash": "Deepseek V4.1 Flash",   # WorkBuddy
    "deepseek-flash": "Deepseek V4.1 Flash",        # DeepSeek Harness
    "hy4-preview": "Hy4 Preview",
    "step-5-preview": "Step 5 Preview",
    "gpt-6.1-sol": "GPT-6.1 Sol",
}


def canon_model(name):
    raw = (name or "").strip()
    if not raw:
        return ""
    key = raw.lower().replace(" ", "-")
    return MODEL_ALIASES.get(key, raw)


def read_history():
    try:
        with open(HISTORY, encoding="utf-8") as f:
            return json.load(f)
    except Exception as exc:  # noqa: BLE001
        return {"_error": str(exc), "days": {}, "quota": {}}


def usage_number(value):
    """Return a finite JSON number, keeping unavailable measurements distinct from zero."""
    if type(value) not in (int, float):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def analytics_day_rows(sources):
    combined = {}
    for raw_source_id, models in sources.items():
        source_id = "workbuddy" if raw_source_id == "workbuddy-cn" else raw_source_id
        source_name = SOURCE_NAMES.get(source_id, source_id)
        color = SOURCE_COLORS.get(source_name, "#8b93a7")
        for raw_model, measurement in models.items():
            model = canon_model(raw_model) or "(未命名)"
            tokens = usage_number(measurement.get("tokens"))
            if tokens is None:
                raise ValueError("History row has no valid token total")

            numeric_fields = ("input", "output")
            optional_usage = {field: usage_number(measurement.get(field)) for field in numeric_fields}
            key = (source_id, model)
            if key not in combined:
                combined[key] = {
                    "source_id": source_id,
                    "source_name": source_name,
                    "color": color,
                    "model": model,
                    "tokens": tokens,
                    **optional_usage,
                }
                continue

            row = combined[key]
            row["tokens"] = usage_number(row["tokens"] + tokens)
            if row["tokens"] is None:
                raise ValueError("History token total exceeds numeric range")
            for field in numeric_fields:
                previous = row[field]
                current = optional_usage[field]
                row[field] = usage_number(previous + current) if previous is not None and current is not None else None
    return sorted(combined.values(), key=lambda row: (
        row["source_name"].casefold(), row["source_id"], -row["tokens"], row["model"].casefold(), row["model"]
    ))


def build_analytics_payload(history, now=None):
    if not isinstance(history, dict) or "_error" in history or not isinstance(history.get("days"), dict):
        raise ValueError("Unable to read valid usage history")

    now = now if now is not None else datetime.now()
    today = now.date()
    history_days = history["days"]
    days = []
    for offset in range(ANALYTICS_DAYS - 1, -1, -1):
        date = (today - timedelta(days=offset)).isoformat()
        rows = analytics_day_rows(history_days.get(date, {}))
        days.append({"date": date, "has_records": bool(rows), "rows": rows})
    return {"today": today.isoformat(), "updated": now.strftime("%H:%M:%S"), "days": days}


def read_quotas():
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(API_URL, headers={"Accept": "application/json"})
        with opener.open(req, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"_error": str(exc), "providers": []}


def fmt_tokens(n):
    n = float(n or 0)
    if n >= 1_000_000_000:
        return "%.2fB" % (n / 1_000_000_000)
    if n >= 1_000_000:
        return "%.1fM" % (n / 1_000_000)
    if n >= 1_000:
        return "%.1fK" % (n / 1_000)
    return "%d" % n


def build_payload():
    hist = read_history()
    api = read_quotas()
    days = hist.get("days", {}) or {}
    today = datetime.now().strftime("%Y-%m-%d")

    day_totals = {}
    for date, sources in days.items():
        total = 0.0
        for _sid, models in (sources or {}).items():
            for _m, rec in (models or {}).items():
                total += float((rec or {}).get("tokens", 0) or 0)
        day_totals[date] = total

    def summarize(sources):
        out = {}
        for sid, models in (sources or {}).items():
            name = SOURCE_NAMES.get(sid, sid)
            bucket = out.setdefault(
                name,
                {"name": name, "tokens": 0.0, "calls": 0, "models": [], "color": SOURCE_COLORS.get(name, "#8b93a7")},
            )
            for model, rec in (models or {}).items():
                rec = rec or {}
                tok = float(rec.get("tokens", 0) or 0)
                calls = int(rec.get("calls", 0) or 0)
                bucket["tokens"] += tok
                bucket["calls"] += calls
                bucket["models"].append(
                    {"model": model, "tokens": tok, "calls": calls, "input": float(rec.get("input", 0) or 0)}
                )
        for bucket in out.values():
            bucket["models"].sort(key=lambda m: -m["tokens"])
        return sorted(out.values(), key=lambda b: -b["tokens"])

    today_sources = summarize(days.get(today, {}))
    today_total = sum(s["tokens"] for s in today_sources)

    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    yest_sources = summarize(days.get(yesterday, {}))
    yest_total = sum(s["tokens"] for s in yest_sources)

    # before dawn the current day is usually empty - show yesterday's breakdown instead
    use_yesterday = today_total <= 0 and yest_total > 0
    view_sources = yest_sources if use_yesterday else today_sources
    view_label = "昨日" if use_yesterday else "今日"

    # ---- models merged across sources (same model, different labels) ----
    merged = {}
    for s in view_sources:
        for m in s["models"]:
            key = canon_model(m["model"]) or "(未命名)"
            e = merged.setdefault(
                key,
                {"model": key, "tokens": 0.0, "calls": 0, "sources": {}, "color": s["color"]},
            )
            e["tokens"] += m["tokens"]
            e["calls"] += int(m.get("calls", 0) or 0)
            e["sources"][s["name"]] = e["sources"].get(s["name"], 0.0) + m["tokens"]

    models_view = sorted(merged.values(), key=lambda e: -e["tokens"])
    for e in models_view:
        ranked = sorted(e["sources"].items(), key=lambda kv: -kv[1])
        e["primary"] = ranked[0][0]
        e["color"] = SOURCE_COLORS.get(ranked[0][0], e["color"])
        e["src_label"] = "+".join(k for k, _ in ranked)

    # ---- quotas from the monitor API ----
    quotas = []
    for prov in (api.get("providers") or []):
        if not isinstance(prov, dict):
            continue
        details = []
        for d in (prov.get("provider_details") or []):
            if not isinstance(d, dict):
                continue
            details.append(
                {
                    "label": d.get("name") or d.get("window_kind") or "quota",
                    "used": float(d.get("used_percent", 0) or 0),
                    "reset": d.get("next_reset_time") or "",
                    "kind": d.get("window_kind") or "quota",
                }
            )
        if not details:
            details.append(
                {
                    "label": "本周额度",
                    "used": float(prov.get("used_percent", 0) or 0),
                    "reset": prov.get("next_reset_time") or "",
                    "kind": "quota",
                }
            )
        quotas.append(
            {
                "id": prov.get("provider_id"),
                "name": prov.get("provider_name") or prov.get("provider_id"),
                "account": prov.get("account_name") or "",
                "state": prov.get("state") or "",
                "desc": prov.get("description") or "",
                "fetched": prov.get("fetched_at") or "",
                "details": details,
            }
        )

    quota_error = api.get("_error") or ""

    # ---- 14 day sparkline ----
    trend = []
    base = datetime.now()
    for i in range(13, -1, -1):
        date = (base - timedelta(days=i)).strftime("%Y-%m-%d")
        trend.append({"date": date, "tokens": day_totals.get(date, 0.0)})

    return {
        "updated": datetime.now().strftime("%H:%M:%S"),
        "today": today,
        "today_total": today_total,
        "yesterday": yesterday,
        "yesterday_total": yest_total,
        "all_total": sum(day_totals.values()),
        "today_sources": today_sources,
        "view_sources": view_sources,
        "view_label": view_label,
        "models": models_view,
        "trend": trend,
        "quotas": quotas,
        "quota_error": quota_error,
        "fmt": {
            "today_total": fmt_tokens(today_total),
            "yesterday_total": fmt_tokens(yest_total),
            "all_total": fmt_tokens(sum(day_totals.values())),
        },
    }


POS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "widget-pos.json")


def save_panel_state(**fields):
    """Persist panel geometry / on-top flag so the host restores it next start."""
    data = {}
    try:
        with open(POS_FILE, encoding="utf-8") as f:
            data = json.load(f) or {}
    except Exception:
        pass
    data.update(fields)
    try:
        with open(POS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass


def find_panel():
    """Locate the panel window by title.

    The class filter is deliberately gone: the Edge --app fallback uses
    Chrome_WidgetWin_1, but the pywebview host is a WinForms window.
    """
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    try:
        u.SetProcessDPIAware()
    except Exception:
        pass

    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):
        title = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, title, 256)
        if u.IsWindowVisible(h) and title.value.startswith("AI 用量"):
            found.append(h)
        return True

    u.EnumWindows(cb, 0)
    return found[0] if found else None


def win_move(dx, dy):
    """Drag the widget by a screen-space delta (physical pixels)."""
    import ctypes
    from ctypes import wintypes

    hwnd = find_panel()
    if not hwnd:
        return False
    u = ctypes.windll.user32
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.SetWindowPos.restype = wintypes.BOOL
    r = wintypes.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    x, y = r.left + int(dx), r.top + int(dy)
    u.SetWindowPos(hwnd, None, x, y, 0, 0, 0x0001 | 0x0004)  # NOSIZE | NOZORDER
    save_panel_state(x=x, y=y, w=r.right - r.left, h=r.bottom - r.top)
    return True


def win_pin(toggle=False):
    """Toggle (or report) the always-on-top state."""
    import ctypes
    from ctypes import wintypes

    hwnd = find_panel()
    if not hwnd:
        return None
    u = ctypes.windll.user32
    # pointer-width HWND args, otherwise HWND_TOPMOST (-1) is truncated on x64
    u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    u.SetWindowPos.restype = wintypes.BOOL
    GWL_EXSTYLE = -20
    WS_EX_TOPMOST = 0x00000008
    ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
    topmost = bool(ex & WS_EX_TOPMOST)
    if toggle:
        topmost = not topmost
        # -1 = HWND_TOPMOST, -2 = HWND_NOTOPMOST
        u.SetWindowPos(hwnd, wintypes.HWND(-1 if topmost else -2),
                       0, 0, 0, 0, 0x0001 | 0x0002)  # NOSIZE|NOMOVE
        save_panel_state(topmost=topmost)
    return topmost


def win_close():
    """Close the panel, force it if the host ignores WM_CLOSE.

    A wedged WinForms/WebView2 message loop would otherwise leave a window that
    looks alive but refuses to go - the very thing that made the panel
    unclosable. WM_CLOSE first (clean exit), then the process if needed.
    """
    import ctypes
    import time
    from ctypes import wintypes

    hwnd = find_panel()
    if not hwnd:
        return False
    u = ctypes.windll.user32
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    u.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
    for _ in range(12):                 # give it ~1.2 s to exit on its own
        time.sleep(0.1)
        if not u.IsWindow(hwnd):
            log("panel closed cleanly")
            return True
    k = ctypes.windll.kernel32
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateProcess.restype = wintypes.BOOL
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x0001, False, pid.value)  # PROCESS_TERMINATE
    if not h:
        return False
    log("panel ignored WM_CLOSE - terminating pid %d" % pid.value)
    ok = bool(k.TerminateProcess(h, 0))
    k.CloseHandle(h)
    return ok


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence access log
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.partition("?")[0]
        if path == "/analytics.json":
            try:
                payload = build_analytics_payload(read_history())
            except (AttributeError, TypeError, ValueError, OverflowError):
                return self._json({"error": "用量记录暂时无法读取"}, status=503)
            return self._json(payload)

        if not self.path.startswith("/data.json"):
            log("GET %s" % path)
        if self.path.startswith("/move"):
            dx = dy = 0
            for part in self.path.split("?", 1)[-1].split("&"):
                k, _, v = part.partition("=")
                if k == "dx":
                    dx = float(v or 0)
                elif k == "dy":
                    dy = float(v or 0)
            win_move(dx, dy)
            return self._json({"ok": True})

        if self.path.startswith("/pin"):
            toggle = "toggle=1" in self.path
            state = win_pin(toggle=toggle)
            return self._json({"topmost": bool(state)})

        if self.path.startswith("/close"):
            win_close()
            return self._json({"ok": True})

        if self.path.startswith("/data.json"):
            body = json.dumps(build_payload(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        is_logo = path == "/logo.png"
        try:
            with open(LOGO_PATH if is_logo else HTML_PATH, "rb") as f:
                body = f.read()
        except OSError:
            if is_logo:
                self.send_error(404)
                return
            body = b"<h1>dashboard.html missing</h1>"
        self.send_response(200)
        self.send_header("Content-Type", "image/png" if is_logo else "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


COLLECTOR_TITLE = "Token 用量"


def hide_windows_titled(prefix):
    """Hide every visible top-level window whose title starts with prefix."""
    import ctypes
    from ctypes import wintypes

    u = ctypes.windll.user32
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def cb(h, _l):
        if not u.IsWindowVisible(h):
            return True
        buf = ctypes.create_unicode_buffer(256)
        u.GetWindowTextW(h, buf, 256)
        if buf.value.startswith(prefix):
            found.append(h)
        return True

    u.EnumWindows(cb, 0)
    for h in found:
        u.ShowWindow(h, 0)  # SW_HIDE
    return len(found)


def guard_collector_window():
    """Keep token-usage-widget's unrendered window from ever surfacing.

    That app is only used for its history.json; its Tauri/WebView2 window has
    never painted on this machine, so a lone SW_HIDE at launch time is a race
    against two of the app's own show() calls (frontend "ready", plus an 8 s
    fallback). Whenever the app wins that race the window pops up with a
    taskbar button, and its tray icon appears to blink. Re-hide hard for the
    first two minutes (launch window), then keep a slow watch for the rest of
    the session.
    """
    import time

    start = time.time()
    while True:
        try:
            n = hide_windows_titled(COLLECTOR_TITLE)
            if n:
                log("hid collector window x%d (t+%ds)" % (n, int(time.time() - start)))
        except Exception as exc:  # noqa: BLE001
            log("guard error: %s" % exc)
        time.sleep(0.2 if time.time() - start < 120 else 0.5)


def log(msg):
    """pythonw has no stdout, so write diagnostics to a file instead."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.log")
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.now().strftime("%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def main():
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        log("bind failed on %d: %s" % (PORT, exc))
        return 1
    log("dashboard listening on http://127.0.0.1:%d" % PORT)
    threading.Thread(target=guard_collector_window, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
