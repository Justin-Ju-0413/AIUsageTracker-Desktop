"""Unified AI usage dashboard.

Merges two local data sources into one compact panel:
  * AIUsageTracker Monitor API (quotas: Codex 5h / weekly, DeepSeek balance, ...)
  * token-usage-widget history.json (token counts per source/model, incl. WorkBuddy)

Serves a static HTML shell plus /data.json and /analytics.json on 127.0.0.1:8765.
Run it detached; it keeps itself alive and refreshes the feed on every request.
"""
import base64
import csv
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import webbrowser
from contextlib import closing, contextmanager, nullcontext
from functools import cached_property
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import parse_qs, urlencode
from uuid import UUID, uuid4

ROAMING_DATA = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
DEFAULT_HISTORY = os.path.join(ROAMING_DATA, "token-usage-widget", "history.json")
HISTORY = os.environ.get("AI_USAGE_TRACKER_HISTORY") or DEFAULT_HISTORY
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
    "Claude Code": "#d97757",  # Anthropic brand warm orange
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
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-haiku-5-5": "Claude Haiku 5.5",
    "claude-fable-5-2": "Claude Fable 5.2",
}


def canon_model(name):
    raw = (name or "").strip()
    if not raw:
        return ""
    key = raw.lower().replace(" ", "-")
    return MODEL_ALIASES.get(key, raw)


def read_history(path=None):
    try:
        with open(path or HISTORY, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        reason = "missing"
    except OSError:
        reason = "unreadable"
    except (ValueError, RecursionError):
        reason = "invalid"
    return {"_error": reason, "days": {}, "quota": {}}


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


def feed_status(history, history_path):
    """Stat only the known bridge beside the configured history, never a path supplied by JSON."""
    offsets = history.get("fileOffsets")
    codex = offsets.get("codex") if isinstance(offsets, dict) else None
    if not isinstance(codex, dict):
        return {"state": "unknown"}
    feed = Path(history_path).absolute().parent / "codex-sync" / "feed" / "rollout-ccusage.jsonl"
    expected = os.path.normcase(os.path.normpath(feed))
    offset = next((value for name, value in codex.items()
                   if isinstance(name, str) and os.path.normcase(os.path.normpath(name)) == expected), None)
    if type(offset) is not int or offset < 0:
        return {"state": "unknown"}
    try:
        info = feed.stat()
        modified = datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat(timespec="seconds")
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, OverflowError, ValueError):
        return {"state": "unreadable"}
    remaining = info.st_size - offset
    if remaining < 0:
        return {"state": "rebuilding", "updated_at": modified}
    return {"state": "pending" if remaining else "consumed", "pending_bytes": remaining, "updated_at": modified}


def collector_status(history, now, history_path=None):
    stamp = history_timestamp(history)
    age = int(now.timestamp() - history["lastUpdated"] / 1000) if stamp else None
    if age is None:
        state = "undated"
    elif age < -60:
        state = "clock"
    elif age >= 300:
        state = "quiet"
    else:
        state = "recent"
    return {"state": state, "age_seconds": max(0, age) if age is not None else None,
            "feed": feed_status(history, history_path or HISTORY)}


def read_codex_usage(path=None):
    days = history_days(read_history(path) if path else read_history())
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


class LibraryError(Exception):
    """A safe, local-only explanation suitable for the data dialog."""


USAGE_COLUMNS = ("date", "source_id", "model", "tokens", "input", "output", "cached_input")


def usage_key(row):
    return row["date"], row["source_id"], row["model"]


def library_records(history, cache):
    """Extract only measurements. Never archive collector checkpoints, events, quota or sessions."""
    try:
        days = history_days(history)
    except ValueError:
        return {}, True
    records, damaged = {}, False
    today = date.today()
    for day, sources in days.items():
        try:
            if parse_iso_day(day) > today or not isinstance(sources, dict):
                raise ValueError
        except (TypeError, ValueError):
            damaged = True
            continue
        valid = {}
        for source, models in sources.items():
            if not sync_text(source, 100) or not isinstance(models, dict):
                damaged = True
                continue
            for model, item in models.items():
                if (not isinstance(model, str) or not sync_text(canon_model(model) or "(未命名)", 200)
                        or not isinstance(item, dict) or "tokens" not in item or not sync_measurement(item)):
                    damaged = True
                    continue
                valid.setdefault(source, {})[model] = item
        for row in analytics_day_rows(valid):
            if not sync_measurement(row):
                damaged = True
                continue
            record = {key: row[key] for key in ("source_id", "model")}
            record.update({key: sync_count(row[key]) for key in ("tokens", "input", "output")})
            record.update(date=day, cached_input=None)
            if row["source_id"] == "codex":
                match = cache.get((day, row["model"]))
                if (match and match[0] == row["tokens"] and 0 <= match[1] <= row["tokens"]
                        and (row["input"] is None or match[1] <= row["input"])):
                    record["cached_input"] = match[1]
            records[usage_key(record)] = record
    return records, damaged


def library_summary(records):
    days = {key[0] for key in records}
    return {"days": len(days), "rows": len(records), "first": min(days, default=None),
            "last": max(days, default=None), "tokens": sum(r["tokens"] for r in records.values())}


def library_bytes(records):
    return sync_json([records[key] for key in sorted(records)]).encode("utf-8")


def library_digest(payload):
    return hashlib.sha256(payload).hexdigest()


def verified_records(payload, digest):
    if not isinstance(payload, bytes) or library_digest(payload) != digest:
        raise LibraryError("备份校验失败，已阻止恢复和导出。")
    try:
        rows = json.loads(payload)
        if not isinstance(rows, list) or not rows:
            raise ValueError
        result = {}
        for row in rows:
            if (not isinstance(row, dict) or row.keys() != set(USAGE_COLUMNS)
                    or not sync_text(row["source_id"], 100) or not sync_text(row["model"], 200)
                    or not sync_measurement(row) or usage_key(row) in result):
                raise ValueError
            parse_iso_day(row["date"])
            cached = row["cached_input"]
            if cached is not None and (row["source_id"] != "codex" or sync_count(cached) is None
                                       or cached > row["tokens"] or row["input"] is not None and cached > row["input"]):
                raise ValueError
            result[usage_key(row)] = row
        return result
    except (ValueError, TypeError, KeyError, RecursionError):
        raise LibraryError("备份内容无效，已阻止恢复和导出。") from None


REPORT_KINDS = {"week": "周报", "month": "月报"}


def report_windows(kind, today, count=12):
    """Yield closed calendar periods, newest first. Weeks start on Monday."""
    if kind not in REPORT_KINDS:
        raise ValueError
    boundary = today - timedelta(days=today.weekday()) if kind == "week" else today.replace(day=1)
    for _ in range(count):
        end = boundary - timedelta(days=1)
        boundary = end - timedelta(days=6) if kind == "week" else end.replace(day=1)
        yield boundary.isoformat(), end.isoformat()


def usage_report(kind, window, previous, records):
    first, last = window
    days, prior, models, sources = {}, {}, {}, {}
    cached = verified_input = verified_rows = row_count = 0
    for (day, source, model), row in records.items():
        tokens = row["tokens"]
        if previous[0] <= day <= previous[1]:
            prior[day] = prior.get(day, 0) + tokens
        if not first <= day <= last:
            continue
        row_count += 1
        for group, key in ((days, day), (models, model), (sources, source)):
            group[key] = group.get(key, 0) + tokens
        read, incoming, outgoing = row["cached_input"], row["input"], row["output"]
        if (None not in (read, incoming, outgoing) and incoming + outgoing == tokens
                and 0 <= read <= incoming):
            cached += read
            verified_input += incoming
            verified_rows += 1
    if not days:
        return None

    def rank(group):
        return [{"name": name, "tokens": value} for name, value in
                sorted(group.items(), key=lambda item: (-item[1], item[0]))]

    total = sum(days.values())
    mean = total / len(days)
    prior_mean = sum(prior.values()) / len(prior) if prior else None
    peak = max(days, key=lambda day: (days[day], day))
    positive = [value for value in days.values() if value > 0]
    baseline = statistics.median(positive) if len(positive) >= 3 else None
    anomalies = []
    if baseline:
        for day, value in sorted(days.items()):
            if value >= 2 * baseline or value <= baseline / 2:
                anomalies.append({"date": day, "tokens": value, "high": value > baseline})
    first_date = date.fromisoformat(first)
    length = (date.fromisoformat(last) - first_date).days + 1
    missing = [(first_date + timedelta(days=i)).isoformat() for i in range(length)]
    return {
        "kind": kind, "first": first, "last": last,
        "days": length, "missing": [day for day in missing if day not in days],
        "recorded": len(days), "tokens": total, "average": mean,
        "priorFirst": previous[0], "priorLast": previous[1], "priorTokens": sum(prior.values()) if prior else None,
        "priorDays": len(prior), "priorAverage": prior_mean,
        "change": mean / prior_mean - 1 if prior_mean else None,
        "peak": {"date": peak, "tokens": days[peak]},
        "models": rank(models), "sources": rank(sources),
        "cached": cached if verified_rows else None, "verifiedInput": verified_input,
        "verifiedRows": verified_rows, "rowCount": row_count,
        "cacheShare": cached / verified_input if verified_input else None,
        "median": baseline, "anomalies": anomalies,
    }


def report_markdown(result):
    def label(value):
        # Keep arbitrary collector names literal even in Markdown viewers with HTML enabled.
        return re.sub(r"([\\`*_{}\[\]()<>#+.!|~-])", r"\\\1", value.replace("&", "&amp;"))

    def percent(value):
        return f"{value:.2%}" if value is not None else "无可比数据"

    overall = result["tokens"]
    peak = result["peak"]
    prior = result["priorTokens"]
    change = result["change"]
    change_text = "无可比基期" if change is None else f"{change:+.2%}" if change else "持平"
    lines = [f"# 本机用量{REPORT_KINDS[result['kind']]} · {result['first']} 至 {result['last']}", ""]
    if overall:
        model, source = result["models"][0], result["sources"][0]
        lines.extend([
            f"本期合计 **{overall:,} Token**。使用量最高的模型为 **{label(model['name'])}**，"
            f"占 {percent(model['tokens']/overall)}。主要来源为 {label(SOURCE_NAMES.get(source['name'],source['name']))}，"
            f"占 {percent(source['tokens']/overall)}。", "",
        ])
    lines.extend([
        "## 周期对比", "",
        "| 周期 | 记录天数 | 总 Token | 有记录日期的日均 Token |",
        "| --- | ---: | ---: | ---: |",
        f"| {result['first']} 至 {result['last']} | {result['recorded']} | {overall:,} | {result['average']:,.1f} |",
        f"| {result['priorFirst']} 至 {result['priorLast']} | {result['priorDays']} | "
        + (f"{prior:,} | {result['priorAverage']:,.1f} |" if prior is not None else "— | — |"), "",
        f"- 日均环比 **{change_text}**。缺失日期不计入日均，已记录的零值计入。",
        f"- 单日峰值出现在 {peak['date']}，共 {peak['tokens']:,} Token"
        + (f"，占本期 {percent(peak['tokens']/overall)}。" if overall else "。"),
    ])
    if result["missing"]:
        lines.append("- 没有记录的日期为 " + "、".join(result["missing"]) + "。")
    if result["cacheShare"] is not None:
        lines.append(f"- 已核对输入 {result['verifiedInput']:,} Token，其中缓存读取 {result['cached']:,} Token，占 {percent(result['cacheShare'])}。"
                     f"覆盖 {result['verifiedRows']} / {result['rowCount']} 条日期、来源和模型记录，缓存已包含在输入中。")
    else:
        lines.append("- 暂无可核对缓存占比的输入数据。")
    for field, title in (("models", "模型排行"), ("sources", "来源排行")):
        lines.extend(["", "## " + title, ""])
        for i, item in enumerate(result[field], 1):
            share = f" · {item['tokens'] / overall:.1%}" if overall else ""
            name = SOURCE_NAMES.get(item["name"],item["name"]) if field=="sources" else item["name"]
            lines.append(f"{i}. {label(name)} · {item['tokens']:,} Token{share}")
    lines.extend(["", "## 用量波动", ""])
    if result["median"] is None:
        lines.append("正用量日期不足 3 天，暂不判断。")
    else:
        high = sum(x["high"] for x in result["anomalies"])
        lines.append(f"正用量日中位数为 {result['median']:,} Token。达到两倍的有 {high} 天，不超过一半的有 "
                     f"{len(result['anomalies'])-high} 天。标记仅用于定位值得回看的日期。")
        lines.append("")
        for item in sorted(result["anomalies"], key=lambda x: -x["tokens"]):
            lines.append(f"- {item['date']} · {item['tokens']:,} Token · {'偏高' if item['high'] else '偏低'}"
                         f" · 中位数的 {item['tokens'] / result['median']:.2f} 倍")
        if not result["anomalies"]:
            lines.append("无明显波动。")
    return "\n".join(lines) + "\n"


class HistoryLibrary:
    """Private local snapshots and reversible, missing-only recovery for a single history path."""

    def __init__(self, directory, history_path, origin, load=read_history, cache=None, clock=time.time):
        self.origin, self.load, self.clock = origin, load, clock
        self.cache = cache or (lambda: {})
        self.token = secrets.token_hex(32)
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.problem = ""
        self.report_problem = ""
        self.exports = Path(directory) / "exports"
        folder = Path(directory) / "history-backups"
        folder.mkdir(parents=True, exist_ok=True)
        source = os.path.normcase(os.path.abspath(history_path)).encode("utf-8")
        self.path = folder / ("usage-v1-" + library_digest(source)[:24] + ".sqlite3")
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, created TEXT NOT NULL, kind TEXT NOT NULL,
                    digest TEXT NOT NULL, payload BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recovery (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, snapshot INTEGER NOT NULL,
                    digest TEXT NOT NULL, payload BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reports (
                    kind TEXT NOT NULL, first_day TEXT NOT NULL, generated TEXT NOT NULL,
                    digest TEXT NOT NULL, payload BLOB NOT NULL, PRIMARY KEY (kind, first_day)
                );
            """)

    @contextmanager
    def connect(self):
        with self.lock, closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            yield db

    @staticmethod
    def auto_enabled(db):
        return db.execute("SELECT value FROM settings WHERE key='auto'").fetchone() != ("off",)

    def set_auto(self, enabled):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES ('auto',?)", ("on" if enabled else "off",))

    @staticmethod
    def report_flags(db):
        prefs = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('week','month')"))
        return {key: prefs.get(key) != "off" for key in REPORT_KINDS}

    def automation(self, changes=None):
        with self.connect() as db:
            if changes is not None:
                if (not changes or not changes.keys() <= {"auto", "week", "month"}
                        or not all(type(v) is bool for v in changes.values())):
                    raise ValueError
                db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                               ((k, "on" if v else "off") for k, v in changes.items()))
            return {"auto": self.auto_enabled(db), **self.report_flags(db)}

    def make_reports(self, kind=None):
        """Rebuild recent closed periods after late arrivals. Never replace good data on read failure."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            kinds = [kind] if kind else [key for key, enabled in self.report_flags(db).items() if enabled]
            if not kinds:
                return
            records, damaged, _ = self.current(db)
            if damaged:
                raise LibraryError("本机历史不完整，已保留上次生成的报告。")
            now = datetime.fromtimestamp(self.clock()).astimezone()
            for key in kinds:
                windows = list(report_windows(key, now.date(), 13))
                for current, previous in zip(windows, windows[1:]):
                    result = usage_report(key, current, previous, records)
                    if not result:
                        continue
                    payload = sync_json(result).encode("utf-8")
                    digest = library_digest(payload)
                    db.execute("""
                        INSERT INTO reports VALUES (?,?,?,?,?)
                        ON CONFLICT(kind,first_day) DO UPDATE SET generated=excluded.generated,
                            digest=excluded.digest, payload=excluded.payload
                        WHERE reports.digest != excluded.digest OR reports.payload != excluded.payload
                    """, (key, current[0], now.isoformat(timespec="seconds"), digest, payload))
            self.report_problem = ""

    def reports(self, kind, first=None):
        with self.connect() as db:
            choices = [row[0] for row in db.execute(
                "SELECT first_day FROM reports WHERE kind=? ORDER BY first_day DESC", (kind,))]
            selected = first or (choices[0] if choices else None)
            result = None
            if selected:
                row = db.execute("SELECT generated,digest,payload FROM reports WHERE kind=? AND first_day=?",
                                 (kind, selected)).fetchone()
                if not row or not isinstance(row[2], bytes) or library_digest(row[2]) != row[1]:
                    raise LibraryError("报告不可用，请重新生成。")
                result = dict(json.loads(row[2]), generated=row[0])
            return {"dates": choices, "report": result, "enabled": self.report_flags(db)[kind],
                    "problem": self.report_problem}

    def report_action(self, path, payload):
        kind = payload.get("kind")
        if not isinstance(kind, str) or kind not in REPORT_KINDS or payload.keys() - {"kind","first"}:
            raise ValueError
        first = payload.get("first")
        if first is not None:
            parse_iso_day(first)
        if path == "/library/generate":
            self.make_reports(kind)
        result = self.reports(kind, first)
        if path == "/library/report-export":
            if not first or not result["report"]:
                raise ValueError
            name = self.write_export("md", lambda out: out.write(report_markdown(result["report"])),
                                     f"usage-{kind}-{first}")
            return {"name": name}
        return result

    @staticmethod
    def layers(db):
        rows, last = {}, None
        for last, payload, digest in db.execute("SELECT id,payload,digest FROM recovery ORDER BY id"):
            for key, row in verified_records(payload, digest).items():
                rows.setdefault(key, row)
        return rows, last

    def current(self, db):
        rows, damaged = library_records(self.load(), self.cache())
        recovered, last = self.layers(db)
        for key, row in recovered.items():
            rows.setdefault(key, row)
        return rows, damaged, last

    def view(self, history, snapshot):
        # Recovery is a local overlay only. The collector and cloud uploader still
        # operate on the original data. A live row always wins, including zero.
        with self.connect() as db:
            recovered, _ = self.layers(db)
        if not recovered:
            return history, snapshot, 0
        check, cache = snapshot or (None, {})
        live, damaged = library_records(history, cache)
        added = recovered.keys() - live.keys()
        if not added and not damaged:
            return history, snapshot, 0
        effective = {**recovered, **live}
        merged, breakdown = {}, dict(cache)
        for key, row in effective.items():
            day, source, model = key
            merged.setdefault(day, {}).setdefault(source, {})[model] = row
            if key in added and source == "codex":
                breakdown.pop((day, model), None)
                if row["cached_input"] is not None:
                    breakdown[day, model] = row["tokens"], row["cached_input"]
        result = dict(history) if isinstance(history, dict) else {}
        result.pop("_error", None)
        result["days"] = merged
        if damaged:
            result["_partial_source"] = True
        return result, (check, breakdown), len(added)

    def backup(self, automatic=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if automatic and not self.auto_enabled(db):
                return None
            rows, damaged, _ = self.current(db)
            if damaged:
                raise LibraryError("原历史不可读或有异常记录，已暂停创建备份。现有备份不受影响。")
            if not rows:
                raise LibraryError("暂无可备份的本机用量。")
            payload = library_bytes(rows)
            digest = library_digest(payload)
            newest = db.execute("SELECT digest,payload FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
            if automatic and newest == (digest, payload):
                self.problem = ""
                return None
            created = datetime.fromtimestamp(self.clock()).astimezone().isoformat(timespec="seconds")
            cursor = db.execute("INSERT INTO snapshots(created,kind,digest,payload) VALUES(?,?,?,?)",
                                (created, "auto" if automatic else "manual", digest, payload))
            if automatic:
                # Manual snapshots and those referenced by an active restore never expire.
                db.execute("""
                    DELETE FROM snapshots WHERE kind='auto'
                    AND id NOT IN (SELECT id FROM snapshots WHERE kind='auto' ORDER BY id DESC LIMIT 24)
                    AND id NOT IN (SELECT max(id) FROM snapshots WHERE kind='auto'
                                   GROUP BY substr(created,1,10) ORDER BY max(id) DESC LIMIT 30)
                    AND id NOT IN (SELECT snapshot FROM recovery)
                """)
            self.problem = ""
            return cursor.lastrowid

    @staticmethod
    def snapshot(db, identifier):
        item = db.execute("SELECT payload,digest FROM snapshots WHERE id=?", (identifier,)).fetchone()
        if not item:
            raise LibraryError("备份不存在，请刷新列表。")
        return verified_records(*item)

    def status(self):
        with self.connect() as db:
            backups = []
            for number, created, kind, digest, payload in db.execute(
                    "SELECT id,created,kind,digest,payload FROM snapshots ORDER BY id DESC"):
                meta = {"id": number, "created": created, "kind": kind, "valid": True}
                try:
                    meta.update(library_summary(verified_records(payload, digest)))
                except LibraryError:
                    meta["valid"] = False
                backups.append(meta)
            last = db.execute("SELECT max(id) FROM recovery").fetchone()[0]
            return {"token": self.token, "auto": self.auto_enabled(db), "backups": backups,
                    "lastRecovery": last, "problem": self.problem}

    def preview(self, identifier, expected=None):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE" if expected is not None else "BEGIN")
            backup = self.snapshot(db, identifier)
            rows, damaged, last = self.current(db)
            missing = {k: backup[k] for k in backup.keys() - rows.keys()}
            fields = ("tokens", "input", "output")
            changed = sum(any(rows[k][f] != backup[k][f] for f in fields) for k in backup.keys() & rows.keys())
            stamp = library_digest(library_bytes(rows) + library_bytes(backup) +
                                   sync_json([identifier, damaged, last]).encode())
            if expected is not None:
                if stamp != expected:
                    raise LibraryError("本机记录或备份已经变化，请重新预览。")
                if not missing:
                    raise LibraryError("没有需要补齐的记录。")
                data = library_bytes(missing)
                db.execute("INSERT INTO recovery(snapshot,digest,payload) VALUES(?,?,?)",
                           (identifier, library_digest(data), data))
            return {"id": identifier, "stamp": stamp, "add": library_summary(missing),
                    "conflicts": changed, "damaged": damaged, "keep": len(rows),
                    "dates": sorted({key[0] for key in missing}, reverse=True)[:5]}

    def undo(self, identifier):
        with self.connect() as db:
            cursor = db.execute("DELETE FROM recovery WHERE id=? AND id=(SELECT max(id) FROM recovery)",
                                (identifier,))
            if not cursor.rowcount:
                raise LibraryError("恢复记录已变化，请刷新后重试。")

    def export(self, form, selection):
        if form not in ("csv", "json") or not isinstance(selection, dict):
            raise ValueError
        with self.connect() as db:
            if selection.keys() == {"backup"}:
                identifier = selection["backup"]
                if type(identifier) is not int or not 0 < identifier < 2**63:
                    raise ValueError
                rows = self.snapshot(db, identifier)
            else:
                rows, damaged, _ = self.current(db)
                if damaged:
                    raise LibraryError("当前历史不完整，请从校验通过的备份导出。")
                if selection:
                    if selection.keys() != {"start", "end", "source", "model"}:
                        raise ValueError
                    start, end, source, model = (selection[k] for k in ("start", "end", "source", "model"))
                    if (not all(isinstance(v, str) for v in (start, end, source, model))
                            or not parse_iso_day(start) <= parse_iso_day(end) <= date.today()):
                        raise ValueError
                    rows = {key: row for key, row in rows.items() if start <= key[0] <= end
                            and (not source or key[1] == source) and (not model or key[2] == model)}
        if not rows:
            raise LibraryError("所选范围没有可导出的记录。")
        exported = []
        for key in sorted(rows):
            row = rows[key]
            entry = {column: row[column] for column in USAGE_COLUMNS}
            cached, incoming, outgoing = row["cached_input"], row["input"], row["output"]
            entry["uncached_input"] = (incoming - cached if None not in (cached, incoming, outgoing)
                                       and incoming + outgoing == row["tokens"] else None)
            if form == "csv":
                # Avoid interpreting untrusted source or model names as spreadsheet formulas.
                for field in ("source_id", "model"):
                    if entry[field].lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
                        entry[field] = "'" + entry[field]
            exported.append(entry)
        def write(stream):
            if form == "csv":
                writer = csv.DictWriter(stream, fieldnames=USAGE_COLUMNS + ("uncached_input",))
                writer.writeheader()
                writer.writerows(exported)
            else:
                json.dump(exported, stream, ensure_ascii=False, allow_nan=False, indent=2)
        return {"name": self.write_export(form, write), **library_summary(rows)}

    def write_export(self, form, write, prefix="ai-usage"):
        self.exports.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromtimestamp(self.clock()).strftime("%Y%m%d-%H%M%S")
        path = self.exports / f"{prefix}-{stamp}-{secrets.token_hex(5)}.{form}"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig" if form == "csv" else "utf-8",
                                             newline="", dir=self.exports, delete=False) as stream:
                temporary = Path(stream.name)
                write(stream)
                stream.flush()
                os.fsync(stream.fileno())
            if path.exists():
                raise LibraryError("文件名冲突，请重试。")
            temporary.rename(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return path.name

    def action(self, path, payload):
        keys = payload.keys()
        if path in ("/library/reports", "/library/generate", "/library/report-export"):
            return self.report_action(path, payload)
        if path == "/library/backup" and not payload:
            return {"id": self.backup()}
        if path == "/library/settings" and keys == {"auto"} and type(payload["auto"]) is bool:
            self.set_auto(payload["auto"])
            return {"ok": True}
        if path == "/library/export" and keys == {"format", "selection"}:
            return self.export(payload["format"], payload["selection"])
        if path == "/library/open" and not payload and os.name == "nt":
            if not self.exports.is_dir():
                raise LibraryError("尚未创建导出目录。")
            os.startfile(self.exports)
            return {"ok": True}
        identifier = payload.get("id")
        if type(identifier) is int and 0 < identifier < 2**63:
            if path == "/library/preview" and keys == {"id"}:
                return self.preview(identifier)
            if (path == "/library/restore" and keys == {"id", "stamp"} and isinstance(payload["stamp"], str)
                    and re.fullmatch("[0-9a-f]{64}", payload["stamp"])):
                return self.preview(identifier, payload["stamp"])
            if path == "/library/undo" and keys == {"id"}:
                self.undo(identifier)
                return {"ok": True}
        raise ValueError

    def allowed(self, handler, write):
        origin = handler.headers.get("Origin")
        if handler.client_address[0] != "127.0.0.1" or handler.headers.get("Host") != self.origin.removeprefix("http://"):
            return False
        if not write:
            return origin in (None, self.origin)
        token = handler.headers.get("X-Library-Token", "").encode("utf-8")
        return origin == self.origin and hmac.compare_digest(token, self.token.encode("ascii"))

    def start(self, cache_ready=None):
        def worker():
            # The first optional offline report can supply cache splits for the whole year.
            # Wait on the backup thread only. A failed report must not stop backups.
            if cache_ready is not None:
                cache_ready.wait(35)
            while not self.stop_event.is_set():
                try:
                    self.backup(automatic=True)
                except LibraryError as exc:
                    self.problem = str(exc)
                except (OSError, sqlite3.Error, ValueError, OverflowError):
                    self.problem = "自动备份未完成，请检查本机磁盘和目录权限。"
                if self.stop_event.is_set():
                    break
                try:
                    self.make_reports()
                except LibraryError as exc:
                    self.report_problem = str(exc)
                except (OSError, sqlite3.Error, ValueError, OverflowError):
                    self.report_problem = "自动报告暂不可用，请检查本机数据目录。"
                if self.stop_event.wait(3600):
                    break
        self.worker = threading.Thread(target=worker, name="usage-backup", daemon=True)
        self.worker.start()


def choose_local_file(field):
    """Only the native file picker can supply a custom path. Never accept it from a web request."""
    import ctypes
    from ctypes import wintypes as w

    class FileDialog(ctypes.Structure):
        _fields_ = [
            ("lStructSize", w.DWORD), ("hwndOwner", w.HWND), ("hInstance", w.HINSTANCE),
            ("lpstrFilter", w.LPCWSTR), ("lpstrCustomFilter", w.LPWSTR), ("nMaxCustFilter", w.DWORD),
            ("nFilterIndex", w.DWORD), ("lpstrFile", w.LPWSTR), ("nMaxFile", w.DWORD),
            ("lpstrFileTitle", w.LPWSTR), ("nMaxFileTitle", w.DWORD), ("lpstrInitialDir", w.LPCWSTR),
            ("lpstrTitle", w.LPCWSTR), ("Flags", w.DWORD), ("nFileOffset", w.WORD), ("nFileExtension", w.WORD),
            ("lpstrDefExt", w.LPCWSTR), ("lCustData", w.LPARAM), ("lpfnHook", w.LPVOID),
            ("lpTemplateName", w.LPCWSTR), ("pvReserved", w.LPVOID), ("dwReserved", w.DWORD), ("FlagsEx", w.DWORD),
        ]

    library = ctypes.WinDLL("comdlg32")
    library.GetOpenFileNameW.argtypes = [ctypes.POINTER(FileDialog)]
    buffer = ctypes.create_unicode_buffer(32768)
    dialog = FileDialog()
    dialog.lStructSize = ctypes.sizeof(dialog)
    dialog.lpstrFile, dialog.nMaxFile = ctypes.cast(buffer, w.LPWSTR), len(buffer)
    dialog.lpstrTitle = "选择本机用量历史" if field == "history" else "选择受信任的 ccusage.exe"
    dialog.lpstrFilter = "用量历史 (*.json)\0*.json\0\0" if field == "history" else "ccusage.exe\0ccusage.exe\0\0"
    dialog.nFilterIndex = 1
    # Explorer, no chdir, existing file and directory, no recent documents.
    dialog.Flags = 0x80000 | 0x8 | 0x1000 | 0x800 | 0x02000000
    if library.GetOpenFileNameW(ctypes.byref(dialog)):
        return buffer.value
    if library.CommDlgExtendedError():
        raise LibraryError("无法打开系统文件选择器。")
    return None


def find_ccusage():
    direct = shutil.which("ccusage.exe")
    if direct:
        return direct
    roots = []
    for name in ("ccusage.cmd", "node.exe"):
        shim = shutil.which(name)
        if shim:
            roots.append(Path(shim).resolve().parent)
    # A desktop launcher may not inherit fnm's temporary shell shim.
    fnm = os.environ.get("FNM_DIR")
    if fnm and Path(fnm).is_absolute() and not Path(fnm).drive.startswith("\\\\"):
        versions = [path for path in (Path(fnm) / "node-versions").glob("v*")
                    if re.fullmatch(r"v\d+\.\d+\.\d+", path.name)]
        versions.sort(key=lambda p: tuple(map(int,p.name[1:].split("."))), reverse=True)
        roots.extend(path / "installation" for path in versions)
    for root in roots:
        binary = (root / "node_modules" / "ccusage" / "node_modules" /
                  "@ccusage" / "ccusage-win32-x64" / "bin" / "ccusage.exe")
        if binary.is_file():
            return str(binary)
    raise LibraryError("未在当前环境中找到 ccusage.exe，请手动选择已安装的程序。")


def local_file(value, field, *, required=True):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError
    path = Path(value)
    valid_name = path.suffix.lower() == ".json" if field == "history" else path.name.lower() == "ccusage.exe"
    if not valid_name or not path.is_absolute() or path.drive.startswith("\\\\"):
        raise LibraryError("请选择本机的 JSON 历史文件或 ccusage.exe。")
    if required and not path.is_file():
        raise LibraryError("所选文件不存在或无法读取。")
    return str(path)


# Windows installations do not necessarily include Python's optional IANA timezone data.
COMMON_ZONES = ("Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "Asia/Singapore", "Asia/Tokyo",
                "Asia/Seoul", "Asia/Kolkata", "Europe/London", "Europe/Paris", "Europe/Berlin",
                "America/Los_Angeles", "America/New_York", "America/Chicago", "America/Denver",
                "Australia/Sydney", "UTC")


class DataProfile:
    """All local readers, caches and writers use the same immutable source path."""

    def __init__(self, directory, origin, config, managed, reuse_sync=None):
        self.history_path = config["history"]
        self.codex_checker = None
        self.codex_config = "disabled"
        if config["enabled"]:
            if config["tool"] and config["timezone"]:
                from codex_check import CodexChecker
                self.codex_checker = CodexChecker(
                    config["tool"], config["timezone"], lambda: read_codex_usage(self.history_path), canon_model,
                    window_days=ANALYTICS_DAYS, cache_days=365)
            else:
                self.codex_config = "incomplete"
        self.library, self.library_error = None, False
        if directory is not None:
            try:
                self.library = HistoryLibrary(directory, self.history_path, origin,
                    load=lambda: read_history(self.history_path),
                    cache=lambda: self.codex_checker.snapshot(date.today().isoformat())[1] if self.codex_checker else {})
            except (OSError, ValueError, sqlite3.Error):
                self.library_error = True
                log("本机用量备份目录无法初始化")
        # The public desktop never opens a pilot store, including one left by an
        # earlier build. The offline fixtures inject their own controller.
        self.sync = reuse_sync if managed else None

    def start(self, start_sync=True):
        if self.codex_checker:
            self.codex_checker.start()
        if self.library:
            self.library.start(self.codex_checker.first_result if self.codex_checker else None)
        if self.sync and start_sync:
            self.sync.start()

    def close(self, stop_sync=True):
        if self.library:
            self.library.stop_event.set()
        if stop_sync and self.sync:
            self.sync.stop()
        if self.codex_checker:
            self.codex_checker.stop()
        if self.library and hasattr(self.library, "worker"):
            self.library.worker.join(timeout=2)


class DesktopSettings:
    def __init__(self, directory, origin, managed, *, picker=choose_local_file, env=None):
        self.directory, self.origin, self.managed = directory, origin, managed
        self.picker = picker
        self.lock = threading.RLock()
        self.picking = threading.Lock()
        self.token = secrets.token_hex(32)
        self.choices = {}
        env = os.environ if env is None else env
        self.pinned = bool(env.get("AI_USAGE_TRACKER_HISTORY"))
        history = os.path.abspath(env.get("AI_USAGE_TRACKER_HISTORY") or HISTORY)
        tool = env.get("AI_USAGE_TRACKER_CCUSAGE") or ""
        zone = env.get("AI_USAGE_TRACKER_CODEX_TIMEZONE") or ""
        self.defaults = {"history": history, "tool": tool, "timezone": zone or "Asia/Shanghai",
                         "enabled": bool(tool and zone)}
        self.config = self.defaults.copy()
        self.warning = ""
        self.path = None
        if directory is not None:
            base = library_digest(os.path.normcase(history).encode("utf-8"))[:24]
            self.path = directory / f"desktop-v1-{base}.json"
            try:
                stored = json.loads(self.path.read_text(encoding="utf-8"))
                self.validate(stored, required=False)
                self.config = stored
            except FileNotFoundError:
                if bool(tool) != bool(zone):
                    self.warning = "环境变量中的对账配置不完整，可在此补充并开启。"
            except (OSError, ValueError, TypeError, LibraryError):
                self.warning = "本机设置读取失败，已使用启动配置。"
        self.current = DataProfile(directory, origin, self.config, managed)

    def validate(self, config, *, required):
        if not isinstance(config, dict) or config.keys() != self.defaults.keys() or type(config["enabled"]) is not bool:
            raise ValueError
        zone = config["timezone"]
        if not isinstance(zone, str) or not re.fullmatch(r"(?:UTC|[A-Za-z][A-Za-z0-9_+-]{0,35}(?:/[A-Za-z0-9_+-]{1,35}){1,2})", zone):
            raise LibraryError("请填写 IANA 时区，例如 Asia/Shanghai。")
        if zone not in COMMON_ZONES and zone != self.defaults["timezone"]:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(zone)
            except ZoneInfoNotFoundError:
                raise LibraryError("无法验证此时区，请选择列表中的时区。") from None
        if config["history"] != self.defaults["history"]:
            if self.pinned:
                raise LibraryError("历史文件由启动环境指定。")
            local_file(config["history"], "history", required=required)
        if not isinstance(config["tool"], str):
            raise ValueError
        if config["enabled"] and not config["tool"]:
            raise LibraryError("请先选择已安装的 ccusage.exe。")
        if config["tool"] and (config["tool"] != self.defaults["tool"] or required and config["enabled"]):
            local_file(config["tool"], "tool", required=required and config["enabled"])

    def status(self):
        with self.lock:
            library = self.current.library
            return {"token": self.token, "config": self.config.copy(), "defaults": self.defaults.copy(),
                    "zones": list(COMMON_ZONES),
                    "pinned": self.pinned, "warning": self.warning,
                    "automation": library.automation() if library else None}

    def pick(self, field, discover=False):
        if field not in ("history", "tool") or (discover and field != "tool"):
            raise ValueError
        if self.pinned and field == "history":
            raise LibraryError("历史文件由启动环境指定。")
        if not self.picking.acquire(blocking=False):
            raise LibraryError("已有文件选择窗口打开。")
        try:
            value = find_ccusage() if discover else self.picker(field)
            if not value:
                return {"cancelled": True}
            path = local_file(value, field)
            result = {"choice": secrets.token_hex(16), "path": path}
            if field == "history":
                rows, damaged = library_records(read_history(path), {})
                if damaged:
                    raise LibraryError("历史文件格式异常，未更改数据源。")
                result["summary"] = library_summary(rows)
            with self.lock:
                self.choices[field] = (result["choice"], path)
            return result
        finally:
            self.picking.release()

    def save(self, payload):
        with self.lock:
            if payload.keys() != self.defaults.keys() or self.path is None:
                raise ValueError
            config = payload.copy()
            for key in ("history", "tool"):
                choice = config[key]
                if choice == "current":
                    config[key] = self.config[key]
                elif choice == "default":
                    config[key] = self.defaults[key]
                elif key in self.choices and choice == self.choices[key][0]:
                    config[key] = self.choices[key][1]
                else:
                    raise ValueError
            self.validate(config, required=True)
            old = self.current
            switching = os.path.normcase(old.history_path) != os.path.normcase(config["history"])
            with old.sync.lock if switching and old.sync else nullcontext():
                if switching and old.sync and (old.sync.session or old.sync.pending):
                    raise LibraryError("请先退出同步，再切换本机历史文件。")
                if switching and config["history"] != self.defaults["history"]:
                    _, damaged = library_records(read_history(config["history"]), {})
                    if damaged:
                        raise LibraryError("选定的历史文件已变化或不可读，请重新选择。")
                new = DataProfile(self.directory, self.origin, config, self.managed,
                                  reuse_sync=None if switching else old.sync)
                if new.library_error:
                    raise LibraryError("无法打开对应的本机数据目录，已保留原设置。")
                self.directory.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(f".settings-{secrets.token_hex(8)}.tmp")
                try:
                    with tmp.open("x", encoding="utf-8") as stream:
                        json.dump(config, stream, ensure_ascii=False)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(tmp, self.path)
                finally:
                    tmp.unlink(missing_ok=True)
                if switching and old.sync:
                    old.sync.stop()
                if old.library:
                    old.library.stop_event.set()
                self.current, self.config = new, config
                self.warning = ""
                self.token = secrets.token_hex(32)
                self.choices.clear()
                new.start(start_sync=new.sync is not old.sync)
            # A command in flight may take up to 30 s. It remains bound to the old profile.
            threading.Thread(target=old.close, args=(False,), daemon=True).start()
            return self.status()

    def allowed(self, handler, write):
        origin = handler.headers.get("Origin")
        if handler.client_address[0] != "127.0.0.1" or handler.headers.get("Host") != self.origin.removeprefix("http://"):
            return False
        if not write:
            return origin in (None, self.origin)
        token = handler.headers.get("X-Settings-Token", "").encode("utf-8")
        return origin == self.origin and hmac.compare_digest(token, self.token.encode("ascii"))


class Handler(BaseHTTPRequestHandler):
    window_controls = True

    @cached_property
    def profile(self):
        # A source change must not mix a previous reader with the new backup or sync store.
        settings = getattr(self.server, "preferences", None)
        return settings.current if settings is not None else self.server

    def load_history(self):
        return read_history(getattr(self.profile, "history_path", None))

    def load_quotas(self):
        return read_quotas()

    def get_codex_snapshot(self, today):
        checker = getattr(self.profile, "codex_checker", None)
        if checker is not None:
            return checker.snapshot(today)
        return {"state": "unavailable", "checked_at": None, "delta": None,
                "reason": getattr(self.profile, "codex_config", "disabled")}, {}

    def log_message(self, *args):  # silence access log
        pass

    def _json(self, obj, status=200):
        if self.command == "POST" and status in (403, 404) and not getattr(self, "_read_body", False):
            # On Windows, closing with an unread body can reset the connection before
            # the client sees the rejection. Discard only a bounded, fixed-size body.
            length = self.headers.get("Content-Length", "")
            if (not self.headers.get("Transfer-Encoding") and re.fullmatch(r"[0-9]{1,4}", length)
                    and 0 < int(length) <= 4096):
                timeout = self.connection.gettimeout()
                try:
                    self.connection.settimeout(0.25)
                    self.rfile.read1(int(length))
                except OSError:
                    pass
                finally:
                    self.connection.settimeout(timeout)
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

    def action_payload(self, limit=1024):
        length = int(self.headers.get("Content-Length", "0"))
        if (not 1 <= length <= limit or self.headers.get("Transfer-Encoding") or
                self.headers.get_content_type() != "application/json"):
            raise ValueError
        self._read_body = True
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError
        return payload

    def settings_request(self, path, write=False):
        settings = getattr(self.server, "preferences", None)
        if settings is None or settings.path is None or (not write and path != "/settings/status"):
            return self._json({"error": "此环境没有本机设置。"}, 404)
        if not settings.allowed(self, write):
            return self._json({"error": "设置请求来源无效或设置已变化，请重新打开设置。"}, 403)
        try:
            if not write:
                result = settings.status()
            else:
                payload = self.action_payload()
                if path == "/settings/select" and payload.keys() == {"field"}:
                    result = settings.pick(payload["field"])
                elif path == "/settings/detect" and not payload:
                    result = settings.pick("tool", discover=True)
                else:
                    with settings.lock:
                        if not settings.allowed(self, True):
                            raise LibraryError("设置已更新，请重新打开设置。")
                        if path == "/settings/apply":
                            result = settings.save(payload)
                        elif path == "/settings/automation" and settings.current.library:
                            result = settings.current.library.automation(payload)
                        else:
                            raise ValueError
        except LibraryError as exc:
            return self._json({"error": str(exc)}, 409)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return self._json({"error": "请检查设置或重新选择文件。"}, 400)
        except (OSError, sqlite3.Error):
            return self._json({"error": "无法访问文件或保存本机设置。"}, 503)
        return self._json(result)

    def library_request(self, path, write=False):
        library = getattr(self.profile, "library", None)
        if getattr(self.profile, "library_error", False):
            return self._json({"error": "无法初始化本机备份库，请检查数据目录和权限。"}, 503)
        if not library or (not write and path != "/library/status"):
            return self._json({"error": "本机数据中心不可用。"}, 404)
        if not library.allowed(self, write):
            return self._json({"error": "本机数据请求来源无效，请刷新面板。"}, 403)
        try:
            result = library.action(path, self.action_payload(4096)) if write else library.status()
        except LibraryError as exc:
            return self._json({"error": str(exc)}, 409)
        except (ValueError, TypeError, OverflowError, RecursionError):
            return self._json({"error": "请求格式无效。"}, 400)
        except (OSError, sqlite3.Error):
            return self._json({"error": "无法访问本机数据目录，请检查磁盘空间与访问权限。"}, 503)
        return self._json(result)

    def local_view(self, snapshot):
        history = self.load_history()
        library = getattr(self.profile, "library", None)
        if library:
            try:
                return library.view(history, snapshot)
            except (LibraryError, sqlite3.Error, OSError):
                library.problem = "恢复记录暂不可读，仅显示采集器原始用量。"
                return history, snapshot, None
        return history, snapshot, 0

    def sync_redirect(self, location, cookie):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Set-Cookie", cookie + "; Path=/sync/auth/callback; HttpOnly; SameSite=Lax")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def sync_get(self, path, query):
        sync = getattr(self.profile, "sync", None)
        if sync is None and path == "/sync/status":
            return self._json({"configured": False})
        if sync is None or not sync.allowed(self):
            return self._json({"error": "同步请求来源无效。"}, 403)
        try:
            if path == "/sync/status" and query in ("", "preview=1"):
                return self._json(sync.status(preview=bool(query)))
            if path == "/sync/analytics":
                params = parse_qs(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
                if any(len(values) != 1 for values in params.values()):
                    raise ValueError
                device = params.pop("device", ["all"])[0]
                if device != "all":
                    sync_id(device)
                span = analytics_range(urlencode({key: values[0] for key, values in params.items()}), date.today())
                result = sync.analytics(span, device)
                if result is None:
                    return self._json({"pending": True}, 202)
                result["window_controls"] = self.window_controls
                return self._json(result)
            if path == "/sync/auth/start":
                tickets = parse_qs(query, strict_parsing=True, max_num_fields=1).get("ticket", [])
                if len(tickets) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43}", tickets[0]):
                    raise ValueError
                result = sync.authorize(tickets[0])
                if result:
                    url, cookie = result
                    return self.sync_redirect(url, "usage_sync=" + cookie + "; Max-Age=300")
                return self._json({"error": "登录已过期，请从面板重新开始。"}, 403)
            if path == sync.callback_path:
                cookies = SimpleCookie()
                cookies.load(self.headers.get("Cookie", ""))
                state = cookies.get("usage_sync")
                values = parse_qs(query, max_num_fields=8).get("code", [])
                if state and re.fullmatch(r"[A-Za-z0-9_-]{43}", state.value):
                    sync.complete_login(values[0] if len(values) == 1 else "", state.value)
                return self.sync_redirect("/sync/auth/done", "usage_sync=; Max-Age=0")
            if path == "/sync/auth/done":
                body = "请返回 AI 用量面板查看登录结果。".encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        except (CookieError, UnicodeError, ValueError):
            return self._json({"error": "同步请求格式无效。"}, 400)
        except (OSError, sqlite3.Error):
            return self._json({"error": "暂时无法读取本机同步状态。"}, 503)
        return self._json({"error": "找不到同步接口。"}, 404)

    def sync_post(self, path):
        sync = getattr(self.profile, "sync", None)
        if sync is None or not sync.allowed(self, write=True):
            return self._json({"error": "同步请求来源无效。"}, 403)
        try:
            payload = self.action_payload()
            if path == "/sync/login" and not payload:
                accepted = sync.login()
            elif path == "/sync/enable" and payload.keys() == {"label"}:
                accepted = sync.enable(payload["label"])
            elif path == "/sync/rename" and payload.keys() == {"label"}:
                accepted = sync.rename(payload["label"])
            elif path == "/sync/now" and not payload:
                accepted = sync.request_sync()
            elif path == "/sync/logout" and not payload:
                accepted = sync.logout()
            else:
                raise ValueError
        except (UnicodeError, ValueError):
            return self._json({"error": "同步请求格式无效。"}, 400)
        except (OSError, sqlite3.Error):
            return self._json({"error": "暂时无法保存本机同步状态。"}, 503)
        if accepted:
            return self._json({"ok": True}, 202)
        return self._json({"error": "当前无法执行同步操作。"}, 409)

    @staticmethod
    def claude_config_view(config):
        """Collector settings the panel may read and edit."""
        return {
            "enabled": config["enabled"],
            "max_file_size_mb": config["max_file_size_mb"],
            "exclude_patterns": config["exclude_patterns"],
            "daemon_enabled": config["daemon_enabled"],
            "daemon_debounce_seconds": config["daemon_debounce_seconds"],
            "daemon_poll_seconds": config["daemon_poll_seconds"],
            "daemon_interval_seconds": config["daemon_interval_seconds"],
        }

    def claude_collector_get(self, path):
        """Handle GET requests for Claude collector API."""
        import sys
        import os
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from claude_collector import CollectorConfig, DiagnosticReport
        from claude_collector import CLAUDE_DIR, HISTORY_PATH
        import claude_daemon

        if path == "/claude-collector/status":
            # Get collector status
            try:
                config = CollectorConfig()
                diagnostic = DiagnosticReport(CLAUDE_DIR, HISTORY_PATH, config)
                report = diagnostic.generate()

                # Simplify for UI
                status = {
                    "enabled": config['enabled'],
                    "claude_exists": report['claude_directory']['exists'],
                    "projects_exists": report['claude_directory']['projects_exists'],
                    "history_writable": report['history_file']['writable'],
                    "total_files": report['session_files']['total_files'],
                    "total_size_mb": report['session_files']['total_size_mb'],
                    "newest_session": report['session_files']['newest_session'],
                    "recommendations": report['recommendations'],
                    "config": self.claude_config_view(config),
                    "daemon": claude_daemon.read_status(),
                }
                return self._json(status)
            except Exception as e:
                return self._json({"error": f"获取状态失败: {str(e)}"}, 500)

        if path == "/claude-collector/diagnose":
            # Full diagnostic report
            try:
                config = CollectorConfig()
                diagnostic = DiagnosticReport(CLAUDE_DIR, HISTORY_PATH, config)
                report = diagnostic.generate()
                report["daemon"] = claude_daemon.read_status()
                return self._json(report)
            except Exception as e:
                return self._json({"error": f"诊断失败: {str(e)}"}, 500)

        return self._json({"error": "找不到接口。"}, 404)

    def start_claude_daemon(self):
        """Spawn the background watcher detached; True when a new process started."""
        import claude_daemon

        try:
            claude_daemon._stop_path().unlink()
        except OSError:
            pass
        if claude_daemon.daemon_running():
            return False
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_daemon.py")
        flags = (subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        subprocess.Popen(
            [sys.executable, script, "--managed"],
            cwd=os.path.dirname(script), creationflags=flags, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
        return True

    def stop_claude_daemon(self):
        """Ask a running background watcher to exit; True when a stop was requested."""
        import claude_daemon

        if not claude_daemon.daemon_running():
            return False
        claude_daemon.request_stop()
        return True

    def claude_collector_admin(self, path):
        """Settings and watcher control; requires the desktop settings token."""
        settings = getattr(self.server, "preferences", None)
        if settings is None or settings.path is None or not settings.allowed(self, True):
            return self._json({"error": "设置请求来源无效或设置已变化，请重新打开设置。"}, 403)
        import sys
        import os
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from claude_collector import CollectorConfig
        import claude_daemon

        try:
            payload = self.action_payload()
        except (UnicodeError, ValueError):
            return self._json({"error": "请求格式无效。"}, 400)

        if path == "/claude-collector/config":
            if payload.keys() - {"enabled", "max_file_size_mb", "exclude_patterns"}:
                return self._json({"error": "请求格式无效。"}, 400)
            try:
                config = CollectorConfig()
                if not config.update(payload):
                    return self._json({"error": "无法保存配置，请检查文件权限。"}, 503)
            except ValueError as error:
                return self._json({"error": f"配置无效: {error}"}, 400)
            return self._json({"ok": True, "config": self.claude_config_view(config),
                               "daemon": claude_daemon.read_status()})

        if path == "/claude-collector/daemon":
            if payload.keys() != {"enabled"} or type(payload["enabled"]) is not bool:
                return self._json({"error": "请求格式无效。"}, 400)
            try:
                config = CollectorConfig()
                if not config.update({"daemon_enabled": payload["enabled"]}):
                    return self._json({"error": "无法保存配置，请检查文件权限。"}, 503)
                if payload["enabled"]:
                    self.start_claude_daemon()
                else:
                    self.stop_claude_daemon()
            except (OSError, ValueError) as error:
                return self._json({"error": f"无法启动后台守护: {error}"}, 500)
            return self._json({"ok": True, "config": self.claude_config_view(config),
                               "daemon": claude_daemon.read_status()})

        return self._json({"error": "找不到接口。"}, 404)

    def claude_collector_post(self, path):
        """Handle POST requests for Claude collector API."""
        if path in ("/claude-collector/config", "/claude-collector/daemon"):
            return self.claude_collector_admin(path)
        import sys
        import os
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from claude_collector import ClaudeCollector, CollectorConfig
        from claude_collector import CLAUDE_DIR, HISTORY_PATH

        if path == "/claude-collector/collect":
            # Run collection
            try:
                config = CollectorConfig()
                if not config['enabled']:
                    return self._json({"error": "采集器已在配置中禁用。"}, 403)

                collector = ClaudeCollector(CLAUDE_DIR, HISTORY_PATH, config, dry_run=False)
                result = collector.run()

                return self._json({
                    "ok": True,
                    "files_processed": result['files_processed'],
                    "files_skipped": result.get('files_skipped', 0),
                    "tokens_collected": result['tokens_collected'],
                    "errors": result['errors'][:5] if result['errors'] else [],  # First 5 errors
                }, 200)
            except Exception as e:
                return self._json({"error": f"采集失败: {str(e)}"}, 500)

        return self._json({"error": "找不到接口。"}, 404)

    def do_POST(self):  # noqa: N802
        updates = getattr(self.server, "updates", None)
        path = self.path
        if path.startswith("/settings/"):
            return self.settings_request(path, write=True)
        if path.startswith("/library/"):
            return self.library_request(path, write=True)
        if path.startswith("/sync/"):
            return self.sync_post(path)
        if path.startswith("/claude-collector/"):
            return self.claude_collector_post(path)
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
            payload = self.action_payload()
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
        if path.startswith("/settings/"):
            return self.settings_request(self.path)
        if path.startswith("/library/"):
            return self.library_request(self.path)
        if path.startswith("/updates/"):
            return self.update_get(path)
        if path.startswith("/sync/"):
            return self.sync_get(path, query)
        if path.startswith("/claude-collector/"):
            return self.claude_collector_get(path)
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
            history = None
            library_enabled = bool(getattr(self.profile, "library", None) or getattr(self.profile, "library_error", False))
            settings_enabled = getattr(getattr(self.server, "preferences", None), "path", None) is not None
            try:
                snapshot = self.get_codex_snapshot(now.date().isoformat())
                history, snapshot, recovered = self.local_view(snapshot)
                payload = build_analytics_payload(
                    history, now=now,
                    codex_snapshot=snapshot,
                    window_controls=self.window_controls,
                    date_range=date_range,
                )
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError):
                reason = history.get("_error") if isinstance(history, dict) else None
                return self._json({
                    "error": "用量记录暂时无法读取", "window_controls": self.window_controls,
                    "library_enabled": library_enabled, "settings_enabled": settings_enabled,
                    "collector": {"state": reason if reason in ("missing", "unreadable") else "invalid"},
                }, status=503)
            if not query:
                payload["collector"] = collector_status(history, now, getattr(self.profile, "history_path", None))
                payload.update(library_enabled=library_enabled, settings_enabled=settings_enabled, recovered_rows=recovered,
                               partial_source=history.get("_partial_source") is True)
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
            return self._json(build_payload(self.local_view(None)[0], self.load_quotas()))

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
        local = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
        server.preferences = DesktopSettings(Path(local) / "AIUsageTracker" if local else None,
                                             f"http://127.0.0.1:{port}", updates is not None)
        server.preferences.current.start()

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
            server.preferences.current.close()
            if updates is not None:
                updates.stop()
    return 0


# Keep the update controller in the versioned files that older launchers install.
CHECK_INTERVAL = 24 * 60 * 60
CHECK_CACHE_SECONDS = 60
CHECK_MANUAL_DELAY = 10
CHECK_TRANSIENT_DELAYS = (15 * 60, 60 * 60)
TRANSIENT_REASONS = {"timeout", "dns", "service", "connection"}
NETWORK_MESSAGES = {
    "timeout": "读取 GitHub 更新信息超时，稍后可重试。",
    "dns": "无法解析更新服务域名，请检查网络和 DNS 设置。",
    "service": "GitHub 更新服务暂时不可用，稍后可重试。",
    "connection": "未能连接更新服务，请检查网络后重试。",
    "tls": "更新服务的安全连接未通过验证，请检查系统时间和网络设置。",
    "http": "更新请求未获接受，请稍后重试。",
}
RELEASE_MANIFEST_ASSET = "update-manifest.json"
BUSY_PHASES = {"checking", "downloading", "restarting"}
CHECK_ERRORS = {
    "rate-limited": "GitHub 暂时限制了更新检查。",
    "network-error": "上次更新检查未完成，请检查网络后重试。",
    "invalid-manifest": "更新清单未通过校验，已停止本次更新。",
    "manual-install": "当前发布包需要手动安装。",
}
SUCCESSFUL_CHECKS = {"current", "available", "manual-install"}
CHECK_OUTCOMES = SUCCESSFUL_CHECKS | CHECK_ERRORS.keys()


def check_failure_reason(error):
    """Classify failures from the installed bootstrap without exposing request URLs or exception text."""
    import socket
    import ssl
    from http.client import HTTPException
    from urllib.error import HTTPError, URLError
    from ota_release import ReleaseError

    if isinstance(error, ReleaseError):
        # Older bootstraps report their total read deadline without a typed cause.
        if str(error) == "读取更新文件超时。":
            return "timeout"
        error = error.__cause__ or error
    if isinstance(error, HTTPError):
        return "service" if 500 <= error.code < 600 else "http"
    if isinstance(error, URLError):
        error = error.reason if isinstance(error.reason, OSError) else error
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, socket.gaierror):
        return "dns"
    if isinstance(error, ssl.SSLError):
        return "tls"
    if isinstance(error, (OSError, HTTPException)):
        return "connection"
    return "manifest"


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
            "checkReason": None, "transientFailures": 0,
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
                    reason = values.get("checkReason")
                    if outcome == "network-error" and isinstance(reason, str) and reason in NETWORK_MESSAGES:
                        self.prefs["checkReason"] = reason
                        count = values.get("transientFailures")
                        if reason in TRANSIENT_REASONS and type(count) is int and count > 0:
                            self.prefs["transientFailures"] = min(count, len(CHECK_TRANSIENT_DELAYS) + 1)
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

    def _next_auto_check(self):
        last = self.prefs["lastAttempt"]
        failures = self.prefs["transientFailures"]
        delay = CHECK_INTERVAL
        if 0 < failures <= len(CHECK_TRANSIENT_DELAYS):
            delay = CHECK_TRANSIENT_DELAYS[failures - 1]
        return max(self.prefs["retryAt"], last + delay if last else 0)

    def status(self):
        with self.lock:
            try:
                saved = self.store.view()
            except (OSError, ValueError):
                saved = {"phase": "error", "error": "本机更新状态无法读取。"}
            release = self.release or {}
            outcome = self.prefs["checkOutcome"]
            reason = self.prefs["checkReason"]
            check_error = NETWORK_MESSAGES.get(reason, CHECK_ERRORS.get(outcome, ""))
            if self.phase in BUSY_PHASES or (outcome == "manual-install" and release):
                check_error = ""
            retry_at = self.prefs["retryAt"]
            if outcome in ("network-error", "invalid-manifest"):
                retry_at = max(retry_at, self.prefs["lastAttempt"] + CHECK_MANUAL_DELAY)
            next_auto = self._next_auto_check() if self.prefs["autoCheck"] else 0
            now = self.clock()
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
                "checkReason": reason,
                "checkMessage": check_error,
                "retryAt": retry_at if retry_at > now else 0,
                "nextAutoAt": next_auto if next_auto > now else 0,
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
            if self.busy() or (automatic and (not self.prefs["autoCheck"] or now < self._next_auto_check())):
                return False
            if now < self.prefs["retryAt"]:
                return False
            if not automatic and self._recent_result(now):
                self.check_cached = True
                return True
            if not automatic and last_attempt and now < last_attempt + CHECK_MANUAL_DELAY:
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

        release, outcome, retry, reason = None, "current", 0, None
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
        except (ValueError, OSError, KeyError, TypeError) as exc:
            reason = check_failure_reason(exc)
            outcome = "invalid-manifest" if reason == "manifest" else "network-error"
        with self.lock:
            checked_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat()
            if outcome in SUCCESSFUL_CHECKS:
                self.release = release
                self.prefs["lastSuccessfulCheck"] = checked_at
            elif outcome == "invalid-manifest":
                self.release = None
            self.phase, self.error = "idle", ""
            self.prefs["lastChecked"] = checked_at
            self.prefs["retryAt"] = retry
            self.prefs["checkOutcome"] = outcome
            self.prefs["checkReason"] = reason if outcome == "network-error" else None
            self.prefs["transientFailures"] = (min(self.prefs["transientFailures"] + 1,
                                                   len(CHECK_TRANSIENT_DELAYS) + 1)
                                               if reason in TRANSIENT_REASONS else 0)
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


SYNC_INTERVAL = 300
SYNC_BATCH_BYTES = 256 * 1024
SYNC_PAGE_SIZE = 16
SYNC_TOKEN_MAX = (1 << 53) - 1


def sync_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sync_id(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Invalid sync identifier")
    return value


def sync_count(value):
    number = usage_number(value)
    if number is None or not 0 <= number <= SYNC_TOKEN_MAX or number != int(number):
        return None
    return int(number)


def sync_text(value, limit):
    return (isinstance(value, str) and 1 <= len(value) <= limit
            and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value))


def sync_label(value):
    if not sync_text(value, 64) or not value.strip():
        raise ValueError("Invalid device label")
    return value.strip()


def sync_measurement(row):
    return (sync_count(row["tokens"]) is not None
            and all(row.get(field) is None or sync_count(row[field]) is not None
                    for field in ("input", "output")))


def sync_digest(rows):
    return hashlib.sha256(sync_json(rows).encode("utf-8")).hexdigest()


def sync_snapshots(history, problems=None):
    days = history_days(history)
    today = date.today()
    snapshots = {}
    if problems is None:
        problems = {}
    for day, sources in days.items():
        try:
            if parse_iso_day(day) > today:
                continue
        except (TypeError, ValueError):
            # Do not echo arbitrary malformed history keys to the panel.
            problems[None] = "invalidDate"
            continue
        try:
            # Validate before alias aggregation can hide a malformed component.
            for models in sources.values():
                for measurement in models.values():
                    if not sync_measurement(measurement):
                        raise ValueError("Invalid token components")
            rows = []
            for item in analytics_day_rows(sources):
                source, model = item["source_id"], item["model"]
                if not sync_measurement(item) or not sync_text(source, 100) or not sync_text(model, 200):
                    raise ValueError("Invalid sync measurement")
                rows.append({"source_id": source, "model": model, "tokens": sync_count(item["tokens"]),
                             "input": sync_count(item["input"]), "output": sync_count(item["output"])})
            if rows:
                # The SQL validator measures jsonb::text, including separator spaces.
                if len(rows) > 4096 or len(json.dumps(rows, ensure_ascii=False).encode()) > SYNC_BATCH_BYTES:
                    problems[day] = "oversize"
                    continue
                snapshots[day] = sorted(rows, key=lambda row: (row["source_id"], row["model"]))
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            problems[day] = "invalid"
    return snapshots


class SyncChanges:
    """A single collector read and its per-day upload decisions."""

    def __init__(self, history, receipts):
        self.receipts = receipts
        self.problems = {}
        try:
            self.rows = sync_snapshots(history, self.problems)
        except ValueError:
            self.rows = {}
            self.problems[None] = "unreadable"
        self.digests = {day: sync_digest(rows) for day, rows in self.rows.items()}
        for day, (_, _, conflict) in receipts.items():
            if conflict:
                self.problems[day] = "conflict"
            elif day not in self.rows and self.problems.get(None) != "unreadable":
                self.problems.setdefault(day, "missing")
        for day, digest in self.digests.items():
            if digest != receipts.get(day, (0, None, None))[1]:
                self.problems.setdefault(day, "pending")

    def acknowledge(self, received):
        for day, revision, accepted, conflict in received:
            self.receipts[day] = revision, accepted, conflict
            if conflict:
                self.problems[day] = "conflict"
            else:
                self.problems.pop(day, None)

    def issues(self):
        # Cache totals only, never a second copy of the collector's model rows.
        return [
            {"day": day, "reason": self.problems[day],
             "localTokens": sum(row["tokens"] for row in self.rows[day]) if day in self.rows else None}
            for day in sorted(self.problems, key=lambda value: value or "", reverse=True)
        ]

    def reconcile(self, downloads, device):
        # Only complete, freshly fetched rows for this device may release a conflict.
        changes = []
        for _, _, entries in downloads:
            for item in entries:
                day = item["day"]
                if item["device_id"] != device or day not in self.rows:
                    continue
                revision, accepted, conflict = self.receipts.get(day, (0, None, None))
                if item["rows"] == self.rows[day]:
                    if conflict:
                        changes.append((day, revision, self.digests[day], None))
                elif accepted:
                    changes.append((day, revision, None, self.digests[day]))
        return changes


def sync_analytics(records, span, devices, device, received_at):
    days = {}
    for _, day, rows in records:
        combined = days.setdefault(day, {})
        for row in rows:
            models = combined.setdefault(row["source_id"], {})
            existing = models.get(row["model"])
            if existing is None:
                models[row["model"]] = {key: row[key] for key in ("tokens", "input", "output")}
                continue
            existing["tokens"] += row["tokens"]
            for key in ("input", "output"):
                if existing[key] is None or row[key] is None:
                    existing[key] = None
                else:
                    existing[key] += row[key]
    now = datetime.now()
    result = build_analytics_payload({"days": days}, now, date_range=span)
    first_days = [item["first_day"] for item in devices
                  if item["first_day"] and (device == "all" or device == item["device_id"])]
    result.update(history_start=min(first_days, default=None),
                  history_updated_at=received_at, codex_check=None)
    return result


def protect_sync_bytes(data, encrypt):
    """Use user-scoped Windows DPAPI, without prompting on a background thread."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptProtectData if encrypt else crypt.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    fn.restype = wintypes.BOOL
    free = ctypes.WinDLL("kernel32").LocalFree
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source, output = Blob(len(data), buffer), Blob()
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free(output.data)


class SyncStore:
    def __init__(self, path, protect=protect_sync_bytes):
        self.path = path
        self.protect = protect
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS uploaded (
                    owner TEXT NOT NULL, day TEXT NOT NULL, revision INTEGER NOT NULL,
                    accepted TEXT, conflict TEXT, PRIMARY KEY (owner, day)
                );
                CREATE TABLE IF NOT EXISTS cloud_days (
                    owner TEXT NOT NULL, day TEXT NOT NULL, device TEXT NOT NULL,
                    rows TEXT NOT NULL, PRIMARY KEY (owner, day, device)
                );
                CREATE TABLE IF NOT EXISTS coverage (
                    owner TEXT NOT NULL, day TEXT NOT NULL, received TEXT NOT NULL,
                    PRIMARY KEY (owner, day)
                );
                CREATE TABLE IF NOT EXISTS calendar_cache (
                    owner TEXT NOT NULL, first_day TEXT NOT NULL, last_day TEXT NOT NULL,
                    received TEXT NOT NULL, entries TEXT NOT NULL,
                    PRIMARY KEY (owner, first_day, last_day)
                );
            """)
            db.execute("INSERT OR IGNORE INTO settings VALUES ('device', ?)", (str(uuid4()),))

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            yield db

    @staticmethod
    def read(db, key):
        row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    @staticmethod
    def write(db, key, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))

    def session(self):
        with self.connect() as db:
            encoded = self.read(db, "session")
        if not encoded:
            return None, False
        saved = json.loads(self.protect(base64.b64decode(encoded, validate=True), False))
        return saved["session"], saved["enabled"] is True

    def save_session(self, session, enabled, label=None):
        payload = sync_json({"session": session, "enabled": enabled}).encode("utf-8")
        encoded = base64.b64encode(self.protect(payload, True)).decode("ascii")
        with self.connect() as db:
            self.write(db, "session", encoded)
            if label is not None:
                self.write(db, "label:" + session["owner"], label)
                db.execute("DELETE FROM settings WHERE key = 'label'")

    def identity(self, owner=None):
        with self.connect() as db:
            device = sync_id(self.read(db, "device"))
            label = self.read(db, f"label:{owner}") if owner else None
            return device, label or f"Windows {device[:4]}"

    def migrate_label(self, owner):
        # Pre-release v1 stored a global label. Only its existing, enabled session may inherit it.
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO settings SELECT ?, value FROM settings WHERE key='label'",
                       (f"label:{owner}",))
            db.execute("DELETE FROM settings WHERE key='label'")

    def queue_label(self, owner, label):
        with self.connect() as db:
            self.write(db, f"label:{owner}", label)
            self.write(db, f"rename:{owner}", label)

    def label_pending(self, owner):
        with self.connect() as db:
            return self.read(db, f"rename:{owner}") is not None

    def confirm_label(self, owner, label):
        with self.connect() as db:
            db.execute("DELETE FROM settings WHERE key=? AND value=?", (f"rename:{owner}", label))

    def clear_session(self, owner):
        with self.connect() as db:
            db.execute("DELETE FROM settings WHERE key IN ('session','label',?,?,?)",
                       (f"catalog:{owner}", f"label:{owner}", f"rename:{owner}"))
            db.execute("DELETE FROM cloud_days WHERE owner = ?", (owner,))
            db.execute("DELETE FROM coverage WHERE owner = ?", (owner,))
            db.execute("DELETE FROM calendar_cache WHERE owner = ?", (owner,))

    def uploads(self, owner):
        with self.connect() as db:
            return {day: (rev, accepted, conflict) for day, rev, accepted, conflict in db.execute(
                "SELECT day, revision, accepted, conflict FROM uploaded WHERE owner = ?", (owner,)
            )}

    @staticmethod
    def _write_receipts(db, owner, received):
        db.executemany("INSERT OR REPLACE INTO uploaded VALUES (?, ?, ?, ?, ?)",
                       ((owner, *row) for row in received))

    def record_uploads(self, owner, received):
        with self.connect() as db:
            self._write_receipts(db, owner, received)

    def catalog(self, owner):
        with self.connect() as db:
            devices = json.loads(self.read(db, f"catalog:{owner}") or "[]")
            received = db.execute("SELECT max(received) FROM coverage WHERE owner = ?", (owner,)).fetchone()[0]
            return devices, received

    def issue_details(self, owner, device, issues):
        details = []
        with self.connect() as db:
            db.execute("BEGIN")
            for issue in issues:
                row = db.execute("""
                    SELECT d.rows, c.received FROM coverage c
                    LEFT JOIN cloud_days d ON d.owner=c.owner AND d.day=c.day AND d.device=?
                    WHERE c.owner=? AND c.day=?
                """, (device, owner, issue["day"])).fetchone()
                local = issue["localTokens"]
                cloud = sum(r["tokens"] for r in json.loads(row[0])) if row and row[0] else None
                details.append(dict(issue, cloudTokens=cloud, receivedAt=row[1] if row else None,
                                    delta=local - cloud if local is not None and cloud is not None else None))
        return details

    def apply_ranges(self, owner, downloads, received, reconciled, requested):
        """Publish every page of this refresh together, independently of upload receipts."""
        with self.connect() as db:
            for (start, end), _, entries in downloads:
                db.execute("DELETE FROM cloud_days WHERE owner = ? AND day BETWEEN ? AND ?",
                           (owner, start.isoformat(), end.isoformat()))
                db.executemany("INSERT INTO cloud_days VALUES (?, ?, ?, ?)",
                               ((owner, row["day"], row["device_id"], sync_json(row["rows"])) for row in entries))
                db.executemany("INSERT OR REPLACE INTO coverage VALUES (?, ?, ?)",
                               ((owner, (start + timedelta(days=offset)).isoformat(), received)
                                for offset in range((end - start).days + 1)))
            self.write(db, f"catalog:{owner}", sync_json(downloads[-1][1]))
            self._write_receipts(db, owner, reconciled)
            if requested:
                # A later overview refresh (e.g. after restart) may replace only the tail of
                # a calendar. Keep its last complete version, pruning superseded subranges.
                first, last = (day.isoformat() for day in requested)
                entries = [(r["device_id"], r["day"], r["rows"]) for _, _, page in downloads
                           for r in page if first <= r["day"] <= last]
                # A moving heatmap must not leave a full copy of the same year for
                # every day it was viewed. Keep January-start calendar snapshots.
                length = (requested[1] - requested[0]).days + 1
                if length in (90, 365) and requested[1] == date.today():
                    db.execute("""
                        DELETE FROM calendar_cache
                        WHERE owner=? AND last_day<? AND substr(first_day, 6) != '01-01'
                          AND julianday(last_day) - julianday(first_day) = ?
                    """, (owner, last, length - 1))
                db.execute("DELETE FROM calendar_cache WHERE owner=? AND first_day>=? AND last_day<=?",
                           (owner, first, last))
                db.execute("INSERT INTO calendar_cache VALUES (?, ?, ?, ?, ?)",
                           (owner, first, last, received, sync_json(entries)))

    def read_range(self, owner, span, device):
        start, end = span
        args = (owner, start.isoformat(), end.isoformat())
        with self.connect() as db:
            db.execute("BEGIN")
            count, received, latest = db.execute(
                "SELECT count(*), min(received), max(received) FROM coverage WHERE owner = ? AND day BETWEEN ? AND ?", args
            ).fetchone()
            if count != (end - start).days + 1 or received != latest:
                saved = db.execute("""
                    SELECT received, entries FROM calendar_cache
                    WHERE owner=? AND first_day<=? AND last_day>=? ORDER BY received DESC LIMIT 1
                """, args).fetchone()
                if not saved:
                    return None
                received, data = saved
                decoded = [(identifier, day, rows) for identifier, day, rows in json.loads(data)
                           if args[1] <= day <= args[2] and device in ("all", identifier)]
            else:
                query = "SELECT device, day, rows FROM cloud_days WHERE owner = ? AND day BETWEEN ? AND ?"
                records = db.execute(query, args) if device == "all" else db.execute(
                    query + " AND device = ?", (*args, device)
                )
                decoded = [(device_id, day, json.loads(rows)) for device_id, day, rows in records]
            devices = json.loads(self.read(db, f"catalog:{owner}") or "[]")
            return decoded, devices, received


class SyncRequestError(RuntimeError):
    def __init__(self, status=None, retry_after=0):
        super().__init__("Cloud sync request failed")
        self.status = status
        self.retry_after = retry_after


class SyncNoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class SyncLoginExpired(SyncRequestError):
    """The provider rejected this client's refresh credential."""


class SyncCloud:
    def __init__(self, url, key, opener=None):
        if (not isinstance(url, str) or not re.fullmatch(r"https://[a-z0-9]{20}\.supabase\.co", url)
                or not isinstance(key, str) or not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]{12,160}", key)):
            raise ValueError("Invalid cloud project configuration")
        self.url = url
        self.key = key
        self.opener = opener or urllib.request.build_opener(SyncNoRedirect())

    def authorization_url(self, callback, challenge):
        return f"{self.url}/auth/v1/authorize?" + urlencode({
            "provider": "github", "redirect_to": callback, "code_challenge": challenge,
            "code_challenge_method": "s256", "scopes": "user:email",
        })

    def exchange(self, code, verifier):
        return self._request("/auth/v1/token?grant_type=pkce", {"auth_code": code, "code_verifier": verifier})

    def refresh(self, refresh_token):
        return self._request("/auth/v1/token?grant_type=refresh_token", {"refresh_token": refresh_token})

    def logout(self, access_token):
        self._request("/auth/v1/logout?scope=local", {}, access_token)

    def rpc(self, name, body, access_token):
        return self._request("/rest/v1/rpc/" + name, body, access_token)

    def _request(self, path, body, access_token=None):
        from urllib.error import HTTPError
        from http.client import HTTPException

        headers = {"apikey": self.key, "Content-Type": "application/json", "Accept": "application/json"}
        if access_token:
            headers["Authorization"] = "Bearer " + access_token
        request = urllib.request.Request(self.url + path, sync_json(body).encode("utf-8"), headers=headers)
        try:
            with self.opener.open(request, timeout=8) as response:
                limit = 8 * 1024 * 1024
                data = response.read(limit + 1)
                if len(data) > limit:
                    raise SyncRequestError()
                return json.loads(data) if data else None
        except HTTPError as error:
            with error:
                retry = error.headers.get("Retry-After", "")
                raise SyncRequestError(error.code, int(retry) if re.fullmatch(r"[0-9]{1,8}", retry) else 0) from None
        except (OSError, HTTPException, ValueError, RecursionError):
            raise SyncRequestError() from None


class SyncController:
    callback_path = "/sync/auth/callback"

    def __init__(self, store, cloud, origin, load_history=read_history, open_browser=webbrowser.open):
        self.store, self.cloud, self.origin = store, cloud, origin
        self.load_history, self.open_browser = load_history, open_browser
        self.token = secrets.token_hex(32)
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.closed = threading.Event()
        self.pending = None
        self.registered = None
        # Session refresh preserves this identity. Signing out invalidates even same-owner requests.
        self.session_key = object()
        self.issues = []
        self.range = None
        self.error = ""
        self.phase = "idle"
        self.retry_at = 0
        self.failures = 0
        self.session, self.enabled = None, False
        try:
            self.session, self.enabled = self.store.session()
            if self.session:
                sync_id(self.session["owner"])
            else:
                self.enabled = False
        except (KeyError, OSError, TypeError, ValueError):
            self.session, self.enabled = None, False
            self.error = "本机登录状态无法读取，请重新登录。"
        if self.enabled:
            self.store.migrate_label(self.session["owner"])
            self.issues = SyncChanges(self.load_history(), self.store.uploads(self.session["owner"])).issues()

    @classmethod
    def configured(cls, origin, history_path=None, *, cloud):
        if os.name != "nt" or not os.environ.get("LOCALAPPDATA"):
            return None
        directory = Path(os.environ["LOCALAPPDATA"]) / "AIUsageTracker" / "sync"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            project = hashlib.sha256(cloud.url.encode("ascii")).hexdigest()[:16]
            if history_path and os.path.normcase(os.path.abspath(history_path)) != os.path.normcase(os.path.abspath(DEFAULT_HISTORY)):
                project += "-" + library_digest(os.path.normcase(os.path.abspath(history_path)).encode("utf-8"))[:24]
            return cls(SyncStore(directory / f"sync-v1-{project}.sqlite3"), cloud, origin,
                       load_history=lambda: read_history(history_path))
        except (OSError, ValueError, sqlite3.Error):
            log("同步项目配置或本机缓存无法读取")
            return None

    def start(self):
        threading.Thread(target=self.background, name="usage-sync", daemon=True).start()
        if self.enabled:
            self.wake.set()

    def stop(self):
        self.closed.set()
        self.wake.set()

    def allowed(self, handler, write=False):
        origin = handler.headers.get("Origin")
        if handler.headers.get("Host") != self.origin.removeprefix("http://"):
            return False
        if not write:
            return origin in (None, self.origin)
        token = handler.headers.get("X-Sync-Token", "").encode("utf-8")
        return origin == self.origin and hmac.compare_digest(token, self.token.encode("ascii"))

    def status(self, preview=False):
        with self.lock:
            if self.pending and self.pending["expires"] <= time.monotonic():
                self.pending = None
                self.phase, self.error = "idle", "登录已过期，请从面板重新开始。"
            owner = self.session["owner"] if self.session else None
            connected = bool(owner)
            enabled = self.enabled
            phase = self.phase
            error = self.error
            retry_at = self.retry_at
            device, label = self.store.identity(owner)
            rename_pending = enabled and self.store.label_pending(owner)
            devices, received = self.store.catalog(owner) if enabled else ([], None)
            for item in devices:
                if item["device_id"] == device:
                    item.update(label=label, isLocal=True)
            count = len(self.issues) if enabled else 0
            details = self.store.issue_details(owner, device, self.issues) if preview and count else []
        status = {
            "configured": True, "token": self.token, "signedIn": connected, "enabled": enabled,
            "label": label, "devices": devices, "phase": phase, "error": error,
            "issueCount": count, "renamePending": rename_pending,
            "retryAt": retry_at if retry_at > time.time() else 0, "receivedAt": received,
        }
        if preview and enabled:
            status["issues"] = details
        if preview and connected and not enabled:
            try:
                days = sorted(sync_snapshots(self.load_history()))
            except ValueError:
                days = []
            status["preview"] = {"first": days[0] if days else None,
                                 "last": days[-1] if days else None, "days": len(days)}
        return status

    def login(self):
        with self.lock:
            if self.session or self.closed.is_set():
                return False
            ticket = secrets.token_urlsafe(32)
            verifier = secrets.token_urlsafe(48)
            self.pending = {
                "ticket": ticket, "verifier": verifier, "expires": time.monotonic() + 300, "cookie": None,
            }
            self.phase, self.error = "signing-in", ""
        try:
            opened = self.open_browser(f"{self.origin}/sync/auth/start?ticket={ticket}")
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            with self.lock:
                self.pending = None
                self.phase, self.error = "idle", "无法打开系统浏览器。"
            return False
        return True

    def authorize(self, ticket):
        with self.lock:
            saved = self.pending
            if (not saved or saved["expires"] <= time.monotonic() or saved["ticket"] is None
                    or not hmac.compare_digest(saved["ticket"], ticket)):
                return None
            cookie = secrets.token_urlsafe(32)
            saved["ticket"] = None
            saved["cookie"] = cookie
            challenge = base64.urlsafe_b64encode(hashlib.sha256(saved["verifier"].encode("ascii")).digest())
            url = self.cloud.authorization_url(self.origin + self.callback_path, challenge.rstrip(b"=").decode("ascii"))
            return url, cookie

    @staticmethod
    def parse_session(response, previous_owner=None):
        user = response.get("user") or {}
        owner = sync_id(user.get("id", previous_owner))
        access, refresh = response.get("access_token"), response.get("refresh_token")
        if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{4,8192}", value)
               for value in (access, refresh)) or previous_owner not in (None, owner):
            raise ValueError("Invalid cloud session")
        expiry = response.get("expires_at")
        if type(expiry) not in (int, float) or not math.isfinite(expiry):
            expires_in = response.get("expires_in", 3600)
            if type(expires_in) is not int or expires_in <= 0:
                raise ValueError("Invalid cloud session expiry")
            expiry = time.time() + expires_in
        return {"owner": owner, "access": access, "refresh": refresh, "expires": expiry}

    def complete_login(self, code, cookie):
        with self.lock:
            saved = self.pending
            if (not saved or saved["expires"] <= time.monotonic() or not saved["cookie"]
                    or not hmac.compare_digest(saved["cookie"], cookie)):
                return False
            saved["cookie"] = None
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", code):
                raise ValueError("Invalid authorization code")
            session = self.parse_session(self.cloud.exchange(code, saved["verifier"]))
            with self.lock:
                if self.pending is not saved or self.closed.is_set():
                    return False
                self.store.save_session(session, False)
                self.session, self.enabled, self.pending = session, False, None
                self.phase, self.error = "idle", ""
            return True
        except (AttributeError, KeyError, OSError, ValueError, sqlite3.Error, SyncRequestError):
            with self.lock:
                if self.pending is saved:
                    self.pending = None
                    self.phase, self.error = "idle", "GitHub 登录未完成，请确认账号已获邀请后重试。"
            return False

    def enable(self, label):
        label = sync_label(label)
        with self.lock:
            if not self.session or self.enabled:
                return False
            self.store.save_session(self.session, True, label)
            self.enabled, self.error = True, ""
            self.registered = None
            self.wake.set()
            return True

    def rename(self, label):
        label = sync_label(label)
        with self.lock:
            if not self.session or not self.enabled:
                return False
            owner = self.session["owner"]
            if self.store.identity(owner)[1] != label:
                self.store.queue_label(owner, label)
                self.registered = None
                self.wake.set()
            return True

    def logout(self):
        with self.lock:
            if not self.session:
                self.pending = None
                self.phase, self.error = "idle", ""
                return True
            old = self.session
            self.store.clear_session(old["owner"])
            self.session_key = object()
            self.token = secrets.token_hex(32)
            self.issues = []
            self.session, self.enabled, self.pending = None, False, None
            self.registered, self.range = None, None
            self.retry_at, self.failures = 0, 0
            self.phase, self.error = "idle", ""

        def revoke():
            try:
                self.cloud.logout(old["access"])
            except SyncRequestError:
                pass

        threading.Thread(target=revoke, daemon=True).start()
        return True

    def request_sync(self, span=None):
        with self.lock:
            if not self.enabled:
                return False
            if span and span != self.range:
                self.range = span
                self.wake.set()
            elif span is None:
                self.wake.set()
            return self.retry_at <= time.time()

    def analytics(self, span, device):
        with self.lock:
            if not self.session or not self.enabled:
                return None
            result = self.store.read_range(self.session["owner"], span, device)
            active = self.phase == "syncing"
        if span != analytics_range("", date.today()):
            self.request_sync(span)
        elif result is None and not active:
            self.request_sync()
        if result is None:
            return None
        records, devices, received_at = result
        return sync_analytics(records, span, devices, device, received_at)

    def _active(self, key):
        if not self.session or not self.enabled or self.session_key is not key or self.closed.is_set():
            raise SyncRequestError(409)
        return self.session

    def _refresh_session(self, key):
        with self.lock:
            old = self._active(key)
        try:
            response = self.cloud.refresh(old["refresh"])
        except SyncRequestError as error:
            if error.status in (400, 401, 403):
                raise SyncLoginExpired(error.status) from error
            raise
        session = self.parse_session(response, old["owner"])
        with self.lock:
            if self._active(key) is not old:
                raise SyncRequestError(409)
            self.store.save_session(session, True)
            self.session = session
        return session

    def _rpc(self, key, name, body):
        with self.lock:
            session = self._active(key)
        refreshed = session["expires"] < time.time() + 30
        if refreshed:
            session = self._refresh_session(key)
        try:
            return self.cloud.rpc(name, body, session["access"])
        except SyncRequestError as error:
            if error.status != 401 or refreshed:
                raise
        session = self._refresh_session(key)
        return self.cloud.rpc(name, body, session["access"])

    def _push(self, key, device, changes):
        with self.lock:
            owner = self._active(key)["owner"]
        batch, hashes, size = [], {}, 0

        def flush():
            if not batch:
                return
            result = self._rpc(key, "sync_push_v1", {"device": device, "snapshots": batch})
            if not isinstance(result, list) or len(result) != len(batch):
                raise ValueError("Invalid sync receipts")
            acknowledged = []
            for item in result:
                day, revision, accepted = item["day"], item["revision"], item["accepted"]
                digest = hashes.pop(day)
                if (type(revision) is not int or revision < 0 or type(accepted) is not bool
                        or (accepted and not revision)):
                    raise ValueError("Invalid sync revision")
                acknowledged.append((day, revision, digest if accepted else None, None if accepted else digest))
            with self.lock:
                self._active(key)
                self.store.record_uploads(owner, acknowledged)
                changes.acknowledge(acknowledged)
            batch.clear()

        for day, rows in sorted(changes.rows.items()):
            if changes.problems.get(day) != "pending":
                continue
            revision = changes.receipts.get(day, (0, None, None))[0]
            snapshot = {"day": day, "revision": revision, "rows": rows}
            item_size = len(sync_json(snapshot).encode("utf-8")) + 1
            if item_size > SYNC_BATCH_BYTES:
                changes.problems[day] = "oversize"
                continue
            if len(batch) >= 31 or size + item_size > SYNC_BATCH_BYTES:
                flush()
                size = 0
            batch.append(snapshot)
            hashes[day] = changes.digests[day]
            size += item_size
        flush()

    def _pull(self, key, span):
        start, end = span
        cursor = None
        entries = []
        device_list = None
        while True:
            page = self._rpc(key, "sync_pull_v1", {
                "first_day": start.isoformat(), "last_day": end.isoformat(),
                "after_day": cursor[0] if cursor else None, "after_device": cursor[1] if cursor else None,
            })
            days = page["days"]
            if not isinstance(days, list) or len(days) > SYNC_PAGE_SIZE:
                raise ValueError("Invalid sync page")
            if device_list is None:
                device_list = page["devices"]
                if not isinstance(device_list, list):
                    raise ValueError("Invalid sync devices")
                device_list = [{"device_id": sync_id(item["device_id"]), "label": str(item["label"])[:64],
                                "first_day": item.get("first_day"), "last_sync": item.get("last_sync")}
                               for item in device_list]
            for item in days:
                day, device, rows = item["day"], sync_id(item["device_id"]), item["rows"]
                if (not start <= parse_iso_day(day) <= end or not isinstance(rows, list)
                        or not 1 <= len(rows) <= 4096):
                    raise ValueError("Invalid cloud day")
                if cursor and (day, device) <= cursor:
                    raise ValueError("Unordered sync page")
                seen = set()
                for row in rows:
                    if (not isinstance(row, dict) or row.keys() != {"source_id", "model", "tokens", "input", "output"}
                            or not sync_text(row["source_id"], 100) or not sync_text(row["model"], 200)
                            or not sync_measurement(row) or (row["source_id"], row["model"]) in seen):
                        raise ValueError("Invalid cloud measurement")
                    seen.add((row["source_id"], row["model"]))
                rows.sort(key=lambda row: (row["source_id"], row["model"]))
                cursor = day, device
                entries.append(item)
            if len(days) < SYNC_PAGE_SIZE:
                break
        return span, device_list, entries

    @staticmethod
    def _spans(requested, problems):
        standard = analytics_range("", date.today())
        spans = [standard]
        if requested and requested[0] < standard[0]:
            spans.append((requested[0], min(requested[1], standard[0] - timedelta(days=1))))
        # Conflicts can predate both the overview and the selected period.
        primary = tuple(spans)
        extra = sorted(parse_iso_day(day) for day in problems if day is not None)
        for day in extra:
            if any(start <= day <= end for start, end in primary):
                continue
            start, end = spans[-1]
            if (day - end).days == 1 and (day - start).days < MAX_ANALYTICS_DAYS:
                spans[-1] = start, day
            else:
                spans.append((day, day))
        return spans

    def synchronize(self):
        with self.lock:
            if (not self.enabled or not self.session or self.phase == "syncing"
                    or time.time() < self.retry_at or self.closed.is_set()):
                return
            owner = self.session["owner"]
            key = self.session_key
            requested = self.range
            self.phase, self.error = "syncing", ""
        changes = None
        try:
            device, label = self.store.identity(owner)
            changes = SyncChanges(self.load_history(), self.store.uploads(owner))
            if self.registered != (owner, label):
                self._rpc(key, "sync_register_v1", {"device": device, "label": label})
                with self.lock:
                    self._active(key)
                    self.store.confirm_label(owner, label)
                    self.registered = (owner, label)
            self._push(key, device, changes)
            downloads = [self._pull(key, span) for span in self._spans(requested, changes.problems)]
            reconciled = changes.reconcile(downloads, device)
            with self.lock:
                self._active(key)
                self.store.apply_ranges(owner, downloads, datetime.now(timezone.utc).isoformat(), reconciled, requested)
                changes.acknowledge(reconciled)
                self.issues = changes.issues()
                self.phase = "idle"
                self.error = ("本机历史暂不可读，已保留云端用量。" if changes.problems.get(None) == "unreadable"
                              else "部分本机用量暂未同步，已保留云端用量。" if changes.problems else "")
                self.retry_at, self.failures = 0, 0
        except (AttributeError, KeyError, OSError, TypeError, ValueError, sqlite3.Error, SyncRequestError) as error:
            with self.lock:
                if self.session_key is not key or not self.session or self.closed.is_set():
                    return
                if changes is not None:
                    self.issues = changes.issues()
                status = getattr(error, "status", None)
                if isinstance(error, SyncLoginExpired):
                    self.phase, self.error = "attention", "登录已失效，请退出同步后重新使用 GitHub 登录。"
                elif status in (400, 401, 403):
                    self.phase, self.error = "attention", "同步服务拒绝了请求，请核对邀请和登录状态。"
                else:
                    self.phase, self.error = "offline", "同步暂时失败，面板将在等待后重试。"
                self.failures += 1
                delay = min(300, 15 * 2 ** min(self.failures, 5))
                self.retry_at = math.ceil(time.time()) + max(delay, getattr(error, "retry_after", 0))

    def background(self):
        while not self.closed.is_set():
            delay = max(1, self.retry_at - time.time()) if self.retry_at else SYNC_INTERVAL
            self.wake.wait(delay)
            self.wake.clear()
            if not self.closed.is_set():
                self.synchronize()


if __name__ == "__main__":
    sys.exit(main(managed_dashboard() if sys.argv[1:] else None))
