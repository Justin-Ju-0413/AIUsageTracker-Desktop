"""Unified AI usage dashboard.

Merges two local data sources into one compact panel:
  * AIUsageTracker Monitor API (quotas: Codex 5h / weekly, DeepSeek balance, ...)
  * token-usage-widget history.json (token counts per source/model, incl. WorkBuddy)

Serves a static HTML shell plus /data.json and /analytics.json on 127.0.0.1:8765.
Run it detached; it keeps itself alive and refreshes the feed on every request.
"""
import errno
import hmac
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

ROAMING_DATA = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
HISTORY = os.environ.get("AI_USAGE_TRACKER_HISTORY") or os.path.join(
    ROAMING_DATA, "token-usage-widget", "history.json"
)
API_URL = "http://localhost:5000/api/usage/grouped"
HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
LOGO_PATH = os.path.join(os.path.dirname(HTML_PATH), "logo.png")
USAGE_CHARTS_PATH = os.path.join(os.path.dirname(HTML_PATH), "usage_charts.js")
UPDATE_UI_PATH = os.path.join(os.path.dirname(HTML_PATH), "update_ui.js")
LOG_PATH = os.path.join(os.path.dirname(HTML_PATH), "dashboard.log")
PORT = 8765
ANALYTICS_DAYS = 30
MAX_ANALYTICS_DAYS = 366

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
            if tokens is None or tokens < 0:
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


def history_days(history):
    if not isinstance(history, dict) or "_error" in history or not isinstance(history.get("days"), dict):
        raise ValueError("Unable to read valid usage history")
    return history["days"]


def history_timestamp(history):
    timestamp = usage_number(history.get("lastUpdated"))
    if timestamp is None or timestamp < 0:
        return None
    try:
        return datetime.fromtimestamp(timestamp / 1000, timezone.utc).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        return None


def read_codex_usage():
    days = history_days(read_history())
    today = datetime.now().date()
    totals = {}
    for offset in range(ANALYTICS_DAYS):
        date = (today - timedelta(days=offset)).isoformat()
        codex = days.get(date, {}).get("codex", {})
        for row in analytics_day_rows({"codex": codex}):
            tokens = row["tokens"]
            if tokens != int(tokens):
                raise ValueError("Codex token count is not an integer")
            totals[date, row["model"]] = int(tokens)
    return totals


def parse_iso_day(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Expected a YYYY-MM-DD date")
    return date.fromisoformat(value)


def analytics_range(query, today):
    if not query:
        return today - timedelta(days=ANALYTICS_DAYS - 1), today
    params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    if set(params) != {"start", "end"} or any(len(values) != 1 for values in params.values()):
        raise ValueError("Expected one start and one end date")
    start = parse_iso_day(params["start"][0])
    end = parse_iso_day(params["end"][0])
    if start > end or end > today or (end - start).days >= MAX_ANALYTICS_DAYS:
        raise ValueError("Date range must contain up to 366 past or current days")
    return start, end


def first_recorded_day(records, today):
    for value in sorted(key for key in records if isinstance(key, str)):
        try:
            day = parse_iso_day(value)
        except ValueError:
            continue
        if day > today:
            break
        sources = records[value]
        if isinstance(sources, dict) and any(
            isinstance(measurement, dict)
            and (tokens := usage_number(measurement.get("tokens"))) is not None
            and tokens >= 0
            for models in sources.values()
            if isinstance(models, dict)
            for measurement in models.values()
        ):
            return value
    return None


def build_analytics_payload(history, now=None, codex_snapshot=None, window_controls=True, *, date_range=None):
    records = history_days(history)

    now = now if now is not None else datetime.now()
    today = now.date()
    start, end = date_range or analytics_range("", today)
    status = {"state": "unavailable", "checked_at": None, "delta": None}
    cache = {}
    if codex_snapshot is not None:
        status, cache = codex_snapshot
    days = []
    for offset in range((end - start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        rows = analytics_day_rows(records.get(day, {}))
        for row in rows:
            if row["source_id"] == "codex":
                counted = cache.get((day, row["model"]))
                if counted is not None and counted[0] == row["tokens"]:
                    cached = counted[1]
                    if row["input"] is None or cached <= row["input"]:
                        row["cached_input"] = cached
        days.append({"date": day, "has_records": bool(rows), "rows": rows})
    return {
        "today": today.isoformat(),
        "updated": now.strftime("%H:%M:%S"),
        "history_updated_at": history_timestamp(history),
        "history_start": first_recorded_day(records, today),
        "codex_check": status,
        "window_controls": window_controls,
        "days": days,
    }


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


def build_usage_overview(history, now):
    days = history_days(history)
    today = now.date().isoformat()

    day_totals = {}
    for date, sources in days.items():
        total = 0.0
        for _sid, models in (sources or {}).items():
            for _m, rec in (models or {}).items():
                total += float((rec or {}).get("tokens", 0) or 0)
        if not math.isfinite(total) or total < 0:
            raise ValueError("Invalid daily token total")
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
                input_tokens = usage_number(float(rec.get("input", 0) or 0)) or 0.0
                bucket["tokens"] += tok
                bucket["calls"] += calls
                bucket["models"].append(
                    {"model": model, "tokens": tok, "calls": calls, "input": input_tokens}
                )
        for bucket in out.values():
            bucket["models"].sort(key=lambda m: -m["tokens"])
        return sorted(out.values(), key=lambda b: -b["tokens"])

    today_sources = summarize(days.get(today, {}))
    today_total = sum(s["tokens"] for s in today_sources)

    yesterday = (now.date() - timedelta(days=1)).isoformat()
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

    trend = []
    for i in range(13, -1, -1):
        date = (now.date() - timedelta(days=i)).isoformat()
        trend.append({"date": date, "tokens": day_totals.get(date, 0.0)})

    return {
        "updated": now.strftime("%H:%M:%S"),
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
        "fmt": {
            "today_total": fmt_tokens(today_total),
            "yesterday_total": fmt_tokens(yest_total),
            "all_total": fmt_tokens(sum(day_totals.values())),
        },
    }


def quota_details(api):
    if not isinstance(api, dict):
        raise ValueError("Invalid quota response")
    providers = api.get("providers")
    if providers is None:
        providers = []
    if not isinstance(providers, list):
        raise ValueError("Invalid quota response")

    def used_percent(record):
        value = float(record.get("used_percent") or 0)
        if not math.isfinite(value):
            raise ValueError("Invalid quota percentage")
        return value

    quotas = []
    for prov in providers:
        if not isinstance(prov, dict):
            continue
        details = []
        for d in (prov.get("provider_details") or []):
            if not isinstance(d, dict):
                continue
            details.append(
                {
                    "label": d.get("name") or d.get("window_kind") or "quota",
                    "used": used_percent(d),
                    "reset": d.get("next_reset_time") or "",
                    "kind": d.get("window_kind") or "quota",
                }
            )
        if not details:
            details.append(
                {
                    "label": "本周额度",
                    "used": used_percent(prov),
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

    return quotas


def build_payload(history=None, api=None):
    now = datetime.now()
    if history is None:
        history = read_history()
    if api is None:
        api = read_quotas()
    try:
        usage = build_usage_overview(history, now)
    except (AttributeError, TypeError, ValueError, OverflowError):
        usage = build_usage_overview({"days": {}}, now)
    try:
        quotas = quota_details(api)
        quota_error = api.get("_error") or ""
    except (AttributeError, TypeError, ValueError, OverflowError):
        quotas, quota_error = [], "额度数据暂时无法读取"
    return {**usage, "quotas": quotas, "quota_error": quota_error}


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
    window_controls = True

    def load_history(self):
        return read_history()

    def load_quotas(self):
        return read_quotas()

    def get_codex_snapshot(self, today):
        checker = getattr(self.server, "codex_checker", None)
        return checker.snapshot(today) if checker is not None else None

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

    def update_get(self, path):
        updates = getattr(self.server, "updates", None)
        if path == "/updates/status":
            if updates is None:
                return self._json({"enabled": False})
            origin = self.headers.get("Origin")
            if updates.matches_host(self) and (origin is None or origin == updates.origin):
                return self._json(updates.status())
            return self._json({"error": "更新请求来源无效。"}, 403)
        if path == "/updates/internal/health" and updates is not None:
            health = updates.health(self)
            if health is not None:
                return self._json(health)
            return self._json({"error": "更新进程身份无效。"}, 403)
        return self._json({"error": "找不到更新接口。"}, 404)

    def do_POST(self):  # noqa: N802
        updates = getattr(self.server, "updates", None)
        path = self.path
        if updates is None or not path.startswith("/updates/"):
            return self._json({"error": "找不到更新接口。"}, 404)
        if path == "/updates/internal/stop":
            if not updates.internal_allowed(self):
                return self._json({"error": "更新进程身份无效。"}, 403)
            self._json({"ok": True}, 202)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if not updates.action_allowed(self):
            return self._json({"error": "更新请求来源无效。"}, 403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (not 1 <= length <= 1024 or self.headers.get("Transfer-Encoding") or
                    self.headers.get_content_type() != "application/json"):
                raise ValueError
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
        except (UnicodeError, ValueError):
            return self._json({"error": "更新请求格式无效。"}, 400)

        if path == "/updates/check" and not payload:
            accepted = updates.check()
        elif path == "/updates/settings" and payload.keys() == {"autoCheck"} and type(payload["autoCheck"]) is bool:
            accepted = updates.set_auto_check(payload["autoCheck"])
        elif path == "/updates/install" and payload.keys() == {"version"} and isinstance(payload["version"], str):
            accepted = updates.apply(payload["version"])
        elif path == "/updates/rollback" and not payload:
            accepted = updates.apply(rollback=True)
        else:
            return self._json({"error": "更新请求格式无效。"}, 400)
        if accepted:
            return self._json({"ok": True}, 202)
        return self._json({"error": "当前无法执行此操作，请稍后重试。"}, 409)

    def do_GET(self):  # noqa: N802
        path, _, query = self.path.partition("?")
        if path.startswith("/updates/"):
            return self.update_get(path)
        if not self.window_controls and path in {"/move", "/pin", "/close"}:
            return self._json({"error": "此会话未启用桌面窗口操作"}, status=403)

        if path == "/analytics.json":
            now = datetime.now()
            try:
                date_range = analytics_range(query, now.date())
            except ValueError:
                return self._json({
                    "error": "统计日期范围无效", "window_controls": self.window_controls,
                }, status=400)
            try:
                payload = build_analytics_payload(
                    self.load_history(), now=now,
                    codex_snapshot=self.get_codex_snapshot(now.date().isoformat()),
                    window_controls=self.window_controls,
                    date_range=date_range,
                )
            except (AttributeError, TypeError, ValueError, OverflowError):
                return self._json({
                    "error": "用量记录暂时无法读取", "window_controls": self.window_controls,
                }, status=503)
            return self._json(payload)

        if self.window_controls and path != "/data.json":
            log("GET %s" % path)
        if path == "/move":
            dx = dy = 0
            for part in self.path.split("?", 1)[-1].split("&"):
                k, _, v = part.partition("=")
                if k == "dx":
                    dx = float(v or 0)
                elif k == "dy":
                    dy = float(v or 0)
            win_move(dx, dy)
            return self._json({"ok": True})

        if path == "/pin":
            toggle = "toggle=1" in self.path
            state = win_pin(toggle=toggle)
            return self._json({"topmost": bool(state)})

        if path == "/close":
            win_close()
            return self._json({"ok": True})

        if path == "/data.json":
            return self._json(build_payload(self.load_history(), self.load_quotas()))

        asset_path, content_type = {
            "/logo.png": (LOGO_PATH, "image/png"),
            "/usage_charts.js": (USAGE_CHARTS_PATH, "application/javascript; charset=utf-8"),
            "/update_ui.js": (UPDATE_UI_PATH, "application/javascript; charset=utf-8"),
        }.get(path, (HTML_PATH, "text/html; charset=utf-8"))
        try:
            with open(asset_path, "rb") as f:
                body = f.read()
        except OSError:
            if asset_path != HTML_PATH:
                self.send_error(404)
                return
            body = b"<h1>dashboard.html missing</h1>"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (datetime.now().strftime("%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def bind_dashboard(port, handoff):
    attempts = 13 if handoff else 1
    for attempt in range(attempts):
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), Handler)
        except OSError as error:
            address_busy = error.errno == errno.EADDRINUSE or getattr(error, "winerror", None) == 10048
            if attempt + 1 == attempts or not address_busy:
                raise
            time.sleep(0.15)


def main(updates=None):
    global LOG_PATH, POS_FILE
    port = PORT if updates is None else updates.port
    if updates is not None:
        LOG_PATH = str(updates.root / "dashboard.log")
        POS_FILE = str(updates.root / "widget-pos.json")
    try:
        server = bind_dashboard(port, updates is not None and updates.handoff)
    except OSError as exc:
        log("bind failed on %d: %s" % (port, exc))
        return 1
    with server:
        server.updates = updates
        checker = None
        executable = os.environ.get("AI_USAGE_TRACKER_CCUSAGE")
        timezone_name = os.environ.get("AI_USAGE_TRACKER_CODEX_TIMEZONE")
        if executable and timezone_name:
            from codex_check import CodexChecker

            checker = CodexChecker(executable, timezone_name, read_codex_usage, canon_model)
            server.codex_checker = checker
            checker.start()

        log("dashboard listening on http://127.0.0.1:%d" % port)
        if updates is None or not updates.handoff:
            threading.Thread(target=guard_collector_window, daemon=True).start()
        if updates is not None:
            updates.start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            if updates is not None:
                updates.stop()
            if checker is not None:
                checker.stop()
    return 0


# Keep the update controller in the versioned files that older launchers install.
CHECK_INTERVAL = 24 * 60 * 60
CHECK_CACHE_SECONDS = 60
RELEASE_MANIFEST_ASSET = "update-manifest.json"
BUSY_PHASES = {"checking", "downloading", "restarting"}
CHECK_ERRORS = {
    "rate-limited": "GitHub 暂时限制了更新检查。",
    "network-error": "上次更新检查未完成，请检查网络后重试。",
    "manual-install": "当前发布包需要手动安装。",
}
SUCCESSFUL_CHECKS = {"current", "available", "manual-install"}
CHECK_OUTCOMES = SUCCESSFUL_CHECKS | CHECK_ERRORS.keys()


class _ReleaseManifestRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 4
    max_repeats = 1

    def __init__(self, latest_url):
        self.latest_url = latest_url
        self.version = None

    def redirect_request(self, request, response, status, message, headers, newurl):
        from ota_release import ReleaseError, _asset_url, _check_url, version_key

        if request.full_url == self.latest_url:
            version = newurl.rsplit("/", 2)[-2] if newurl.count("/") >= 2 else ""
            try:
                version_key(version)
            except ValueError as error:
                raise ReleaseError("更新清单没有跳转到正式版本。") from error
            if newurl != _asset_url(version, RELEASE_MANIFEST_ASSET):
                raise ReleaseError("更新清单跳转到了不受信任的地址。")
            self.version = version
        else:
            _check_url(newurl, request.full_url)
        return super().redirect_request(request, response, status, message, headers, newurl)


class StaticReleaseSource:
    """Read the latest public release asset and reuse the bootstrap's install checks."""

    def __init__(self):
        from ota_release import ReleaseSource

        self.github = ReleaseSource()

    def latest(self):
        from ota_release import (
            BOOTSTRAP_API, DIGEST_PATTERN, MAX_ARCHIVE_SIZE, MAX_MANIFEST_SIZE, RELEASES_URL,
            IncompatibleRelease, ReleaseError, ReleaseSource, _read_json,
        )

        url = f"{RELEASES_URL}/latest/download/{RELEASE_MANIFEST_ASSET}"
        redirect = _ReleaseManifestRedirect(url)
        downloader = ReleaseSource(urllib.request.build_opener(redirect))
        raw = downloader._download(url, MAX_MANIFEST_SIZE, missing_ok=True)
        if raw is None:
            # Older official releases did not include the static manifest.
            release = self.github.latest()
            if release is None:
                raise ReleaseError("暂时无法确认最新正式版本。")
            return release

        manifest = _read_json(raw)
        version = redirect.version
        if not isinstance(manifest, dict) or version is None or manifest.get("version") != version:
            raise ReleaseError("更新清单的版本与正式发布标签不一致。")
        schema, bootstrap = manifest.get("schema"), manifest.get("bootstrap_api")
        if type(schema) is not int or type(bootstrap) is not int or manifest.get("platform") != "windows-x64":
            raise ReleaseError("更新清单的格式无效。")
        if schema != 1 or bootstrap != BOOTSTRAP_API:
            raise IncompatibleRelease(version)
        digest, size = manifest.get("sha256"), manifest.get("size")
        if (not isinstance(digest, str) or not DIGEST_PATTERN.fullmatch(digest)
                or type(size) is not int or not 0 < size <= MAX_ARCHIVE_SIZE):
            raise ReleaseError("更新清单中的安装包摘要或大小无效。")
        return {"version": version, "url": f"{RELEASES_URL}/tag/{version}", "digest": digest, "size": size}

    def stage(self, release, destination):
        return self.github.stage(release, destination)


def _check_time(value):
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


class UpdateController:
    def __init__(self, root, version, nonce, port, *, handoff=False, source=None, clock=time.time):
        from ota_state import UpdateStore

        self.root = Path(root)
        self.store = UpdateStore(self.root)
        self.version = version
        self.nonce = nonce
        self.port = port
        self.handoff = handoff
        self.origin = f"http://127.0.0.1:{port}"
        self.token = secrets.token_hex(32)
        self.source = StaticReleaseSource() if source is None else source
        self.clock = clock
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.prefs = {
            "autoCheck": True, "lastChecked": None, "lastAttempt": 0,
            "retryAt": 0, "checkOutcome": None, "checkedVersion": None, "lastSuccessfulCheck": None,
        }
        try:
            values = self.store.read_preferences()
            if isinstance(values, dict):
                if type(values.get("autoCheck")) is bool:
                    self.prefs["autoCheck"] = values["autoCheck"]
                checked_version = values.get("checkedVersion")
                if checked_version in (None, self.version) and isinstance(values.get("lastChecked"), str):
                    self.prefs["lastChecked"] = values["lastChecked"]
                for key in ("lastAttempt", "retryAt"):
                    if type(values.get(key)) is int and values[key] >= 0:
                        self.prefs[key] = values[key]
                outcome = values.get("checkOutcome")
                last_success = values.get("lastSuccessfulCheck")
                if (last_success is None and isinstance(checked_version, str)
                        and isinstance(outcome, str) and outcome in SUCCESSFUL_CHECKS):
                    last_success = values.get("lastChecked")
                if _check_time(last_success) is not None:
                    self.prefs["lastSuccessfulCheck"] = last_success
                if checked_version == self.version and isinstance(outcome, str) and outcome in CHECK_OUTCOMES:
                    self.prefs.update(checkOutcome=outcome, checkedVersion=self.version)
                elif self.prefs["retryAt"] > 0 and (
                    outcome == "rate-limited" or checked_version is None and "checkOutcome" not in values
                ):
                    # The GitHub cooldown applies across panel versions.
                    self.prefs.update(checkOutcome="rate-limited", checkedVersion=self.version)
                    if isinstance(values.get("lastChecked"), str):
                        self.prefs["lastChecked"] = values["lastChecked"]
        except (OSError, ValueError):
            pass
        self.release = None
        self.check_cached = False
        self.phase = "idle"
        self.error = ""

    def save_preferences(self):
        self.store.write_preferences(self.prefs)

    def start(self):
        threading.Thread(target=self.background, daemon=True).start()

    def stop(self):
        self.closed.set()

    def background(self):
        if self.closed.wait(5):
            return
        while not self.closed.is_set():
            self.check(automatic=True)
            self.closed.wait(60)

    def status(self):
        with self.lock:
            try:
                saved = self.store.view()
            except (OSError, ValueError):
                saved = {"phase": "error", "error": "本机更新状态无法读取。"}
            release = self.release or {}
            outcome = self.prefs["checkOutcome"]
            check_error = CHECK_ERRORS.get(outcome, "")
            if self.phase in BUSY_PHASES or (outcome == "manual-install" and release):
                check_error = ""
            retry_at = self.prefs["retryAt"]
            phase = self.phase
            if saved.get("phase") == "restarting" or phase == "restarting":
                phase = "restarting"
            elif phase == "idle" and saved.get("phase") in {"rolled-back", "error"}:
                phase = saved["phase"]
            elif phase == "idle" and check_error:
                phase = "error"
            return {
                "enabled": True,
                "token": self.token,
                "current": self.version,
                "previous": saved.get("previous"),
                "available": release.get("version"),
                "releaseUrl": release.get("url"),
                "notes": release.get("notes", ""),
                "installable": bool(release) and release.get("installable", True),
                "autoCheck": self.prefs["autoCheck"],
                "lastChecked": self.prefs["lastChecked"],
                "lastSuccessfulCheck": self.prefs["lastSuccessfulCheck"],
                "checkCached": self.check_cached,
                "checkOutcome": outcome,
                "retryAt": retry_at if retry_at > self.clock() else 0,
                "phase": phase,
                "error": self.error or saved.get("error") or check_error,
            }

    def busy(self):
        try:
            return self.phase in BUSY_PHASES or self.store.view().get("phase") == "restarting"
        except (OSError, ValueError):
            return True

    def _recent_result(self, now):
        outcome = self.prefs["checkOutcome"]
        last_success = self.prefs["lastSuccessfulCheck"]
        reusable = outcome == "current" or (outcome in SUCCESSFUL_CHECKS and self.release is not None)
        if not reusable or self.phase == "error" or last_success != self.prefs["lastChecked"]:
            return False
        checked_at = _check_time(last_success)
        return (checked_at is not None
                and timedelta(0) <= datetime.fromtimestamp(now, timezone.utc) - checked_at
                < timedelta(seconds=CHECK_CACHE_SECONDS))

    def check(self, automatic=False):
        with self.lock:
            now = self.clock()
            last_attempt = self.prefs["lastAttempt"]
            if self.busy() or (automatic and (not self.prefs["autoCheck"] or last_attempt and now < last_attempt + CHECK_INTERVAL)):
                return False
            if now < self.prefs["retryAt"]:
                return False
            if not automatic and self._recent_result(now):
                self.check_cached = True
                return True
            if not automatic and last_attempt and now < last_attempt + 10:
                return False
            self.check_cached = False
            self.prefs["lastAttempt"] = int(now)
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.prefs["lastAttempt"] = last_attempt
                self.phase, self.error = "error", "无法保存更新检查状态。"
                return False
            self.phase, self.error = "checking", ""
            threading.Thread(target=self.fetch_release, daemon=True).start()
            return True

    def fetch_release(self):
        from ota_release import IncompatibleRelease, RateLimited, version_key

        release, outcome, retry = None, "current", 0
        try:
            release = self.source.latest()
            if release:
                if version_key(release["version"]) > version_key(self.version):
                    outcome = "available"
                else:
                    release = None
        except IncompatibleRelease as exc:
            if exc.version and version_key(exc.version) > version_key(self.version):
                release = {"version": exc.version, "url": exc.url, "notes": exc.notes, "installable": False}
                outcome = "manual-install"
            elif not exc.version:
                outcome = "manual-install"
        except RateLimited as exc:
            retry = math.ceil(self.clock()) + exc.retry_after
            outcome = "rate-limited"
        except (ValueError, OSError, KeyError):
            outcome = "network-error"
        with self.lock:
            checked_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
            if outcome in SUCCESSFUL_CHECKS:
                self.release = release
                self.prefs["lastSuccessfulCheck"] = checked_at
            self.phase, self.error = "idle", ""
            self.prefs["lastChecked"] = checked_at
            self.prefs["retryAt"] = retry
            self.prefs["checkOutcome"] = outcome
            self.prefs["checkedVersion"] = self.version
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.phase, self.error = "error", "无法保存更新检查状态。"

    def set_auto_check(self, enabled):
        with self.lock:
            old = self.prefs["autoCheck"]
            self.prefs["autoCheck"] = enabled
            try:
                self.save_preferences()
            except (OSError, ValueError):
                self.prefs["autoCheck"] = old
                self.phase, self.error = "error", "无法保存自动检查设置。"
                return False
            return True

    def apply(self, version=None, *, rollback=False):
        with self.lock:
            if self.busy():
                return False
            release = self.release
            if rollback:
                version = self.store.view().get("previous")
                if not version or version == self.version:
                    return False
            elif not release or version != release["version"] or not release.get("installable", True):
                return False
            self.phase, self.error = "downloading", ""
            threading.Thread(target=self.prepare, args=(version, release, rollback), daemon=True).start()
            return True

    def prepare(self, version, release, rollback):
        from ota_release import IncompatibleRelease

        transaction = None
        try:
            if not rollback:
                self.store.stage(self.source, release)
            transaction = self.store.begin(version, self.nonce, rollback=rollback)
            # The helper is the only process that may commit or roll back the transition.
            flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
            subprocess.Popen(
                [sys.executable, str(self.root / "ota_state.py"), "apply", transaction, str(self.port)],
                cwd=self.root, creationflags=flags, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
            )
            with self.lock:
                # The journal is authoritative after handing off to the worker. If
                # it aborts before stopping this process, its error remains visible.
                self.phase = "idle"
        except (ValueError, OSError, RuntimeError) as exc:
            if transaction is not None:
                try:
                    self.store.abort(transaction, "无法启动升级进程，当前版本继续运行。")
                except (ValueError, OSError, RuntimeError):
                    pass
            with self.lock:
                if isinstance(exc, IncompatibleRelease) and self.release:
                    self.release = {**self.release, "installable": False}
                    self.error = "此版本需要手动安装。"
                else:
                    self.error = "下载、校验或启动升级失败，当前版本继续运行。"
                self.phase = "error"

    def matches_host(self, handler):
        return handler.client_address[0] == "127.0.0.1" and handler.headers.get("Host") == f"127.0.0.1:{self.port}"

    def matches_origin(self, handler):
        return self.matches_host(handler) and handler.headers.get("Origin") == self.origin

    def action_allowed(self, handler):
        return self.matches_origin(handler) and hmac.compare_digest(handler.headers.get("X-Update-Token", "").encode("utf-8"), self.token.encode("ascii"))

    def internal_allowed(self, handler):
        return (self.matches_host(handler) and not handler.headers.get("Origin") and
                hmac.compare_digest(handler.headers.get("X-Update-Instance", "").encode("utf-8"), self.nonce.encode("ascii")))

    def health(self, handler):
        challenge = handler.headers.get("X-Update-Challenge", "")
        if (not self.matches_host(handler) or handler.headers.get("Origin") or
                not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", challenge)):
            return None
        proof = hmac.digest(self.nonce.encode("ascii"), f"{self.version}:{challenge}".encode("ascii"), "sha256")
        return {"version": self.version, "proof": proof.hex()}


def managed_dashboard():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--managed-root", required=True, type=Path)
    parser.add_argument("--managed-nonce", required=True)
    parser.add_argument("--managed-port", type=int, default=PORT)
    parser.add_argument("--managed-handoff", action="store_true")
    args = parser.parse_args()
    root = args.managed_root.resolve()
    runtime = Path(__file__).resolve().parent
    if (not (root / "ota_manifest.json").is_file() or
            not (runtime == root or runtime.is_relative_to(root / ".updates")) or
            not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", args.managed_nonce) or not 1 <= args.managed_port <= 65535):
        parser.error("Invalid managed dashboard context")
    sys.path.insert(1, str(root))
    from ota_release import verify_runtime

    version = verify_runtime(runtime)["version"]
    return UpdateController(root, version, args.managed_nonce, args.managed_port, handoff=args.managed_handoff)


if __name__ == "__main__":
    sys.exit(main(managed_dashboard() if sys.argv[1:] else None))
