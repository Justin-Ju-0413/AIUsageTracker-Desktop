"""Compare collected Codex usage with an opt-in local ccusage report."""

import json
import os
import subprocess
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta


def token_count(value):
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Codex token count")
    return value


def parse_report(report, normalize_model):
    usage = {}
    cache = {}
    seen_days = set()
    total = 0
    if not isinstance(report["daily"], list):
        raise ValueError("Invalid Codex daily report")
    for entry in report["daily"]:
        day = entry["date"]
        if date.fromisoformat(day).isoformat() != day or day in seen_days:
            raise ValueError("Invalid or repeated Codex day")
        seen_days.add(day)
        day_total = 0
        for name, counts in entry["models"].items():
            model = normalize_model(name)
            if not model:
                raise ValueError("Missing Codex model")
            tokens = token_count(counts["totalTokens"])
            cached = token_count(counts["cacheReadTokens"]) if "cacheReadTokens" in counts else None
            if cached is not None and cached > tokens:
                raise ValueError("Cache reads exceed total Codex tokens")
            if cached is not None and "inputTokens" in counts and "outputTokens" in counts:
                components = (token_count(counts["inputTokens"]) + token_count(counts["outputTokens"])
                              + token_count(counts.get("cacheCreationTokens", 0)) + cached)
                if components != tokens:
                    raise ValueError("Codex token components disagree with the model total")

            key = (day, model)
            previous_tokens = usage.get(key, 0)
            previous = cache.get(key)
            usage[key] = previous_tokens + tokens
            if cached is None or (key in cache and previous is None):
                cache[key] = None
            else:
                cache[key] = (usage[key], cached + (previous[1] if previous else 0))
            day_total += tokens
        if day_total != token_count(entry["totalTokens"]):
            raise ValueError("Codex model totals disagree with the day total")
        total += day_total
    if total != token_count(report["totals"]["totalTokens"]):
        raise ValueError("Codex day totals disagree with the report total")
    return usage, {key: value for key, value in cache.items() if value is not None}


class CodexChecker:
    def __init__(self, executable, timezone_name, read_usage, normalize_model, interval=60, *,
                 runner=subprocess.run, clock=datetime.now):
        self.executable = os.fspath(executable)
        self.timezone_name = timezone_name
        self.read_usage = read_usage
        self.normalize_model = normalize_model
        self.interval = interval
        self.runner = runner
        self.clock = clock
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._result = None
        self._day = None
        self._ahead = 0

    def start(self):
        with self._lock:
            if self._thread is None and not self._stop.is_set():
                self._thread = threading.Thread(target=self._run, name="codex-check", daemon=True)
                self._thread.start()

    def stop(self):
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join()

    def snapshot(self, today):
        with self._lock:
            if self._result is None or self._result[0] != today:
                return {"state": "pending", "checked_at": None, "delta": None}, {}
            _, status, cache = self._result
            return status.copy(), cache.copy()

    def _run(self):
        while not self._stop.is_set():
            started = time.monotonic()
            self._check_once()
            self._stop.wait(max(0, self.interval - (time.monotonic() - started)))

    def _read_report(self, day):
        since = day - timedelta(days=29)
        result = self.runner(
            [self.executable, "codex", "daily", "--offline", "--no-cost", "--timezone", self.timezone_name,
             "--json", "--since", since.isoformat(), "--until", day.isoformat()],
            env=dict(os.environ, CCUSAGE_TELEMETRY_DISABLED="1"),
            check=True, capture_output=True, encoding="utf-8", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return parse_report(json.loads(result.stdout), self.normalize_model)

    def _check_once(self):
        day = self.clock().date()
        today = day.isoformat()
        if today != self._day:
            self._day, self._ahead = today, 0
        try:
            usage, cache = self._read_report(day)
            expected = Counter({model: count for (date_key, model), count in usage.items() if date_key == today})
            collected = Counter({
                model: token_count(count) for (date_key, model), count in self.read_usage().items()
                if date_key == today
            })
            delta = sum(expected.values()) - sum(collected.values())
            self._ahead = self._ahead + 1 if delta > 0 else 0
            if delta > 0:
                state = "lagging" if self._ahead >= 2 else "pending"
            else:
                state = "current" if expected == collected else "different"
        except (AttributeError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError):
            self._ahead = 0
            state, cache, delta = "unavailable", {}, None
        status = {"state": state, "checked_at": self.clock().astimezone().isoformat(timespec="seconds"), "delta": delta}
        with self._lock:
            self._result = (today, status, cache)
