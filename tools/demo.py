"""Serve the real dashboard with in-memory synthetic usage and quota data."""

import argparse
import sys
import webbrowser
from datetime import date, datetime, timedelta
from functools import lru_cache
from http.server import ThreadingHTTPServer
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
from dashboard import Handler, canon_model


@lru_cache(maxsize=2)
def demo_usage(today):
    days = {}
    cached = {}
    usage_pattern = (665_000, 940_000, 782_000, 1_211_000, 907_000, 1_435_000, 1_752_000)
    for offset in range(399, -1, -1):
        usage_date = today - timedelta(days=offset)
        if offset and usage_date.toordinal() % 17 == 0:
            continue
        day = usage_date.isoformat()
        season = 70 + (usage_date.month * 13 % 48)
        total = usage_pattern[usage_date.weekday()] * season // 100
        second_model_total = total * 3 // 10
        codex_models = {
            "gpt-5.4": total - second_model_total,
            "gpt-5.3-codex": second_model_total,
        }
        days[day] = {
            "codex": {},
            "workbuddy-cn": {"DeepSeek V4.1 Flash": token_row(total // 4)},
            "claude-code": {"Claude Sonnet": token_row(total // (5 + usage_date.weekday()))},
        }
        for model, model_total in codex_models.items():
            row = token_row(model_total)
            days[day]["codex"][model] = row
            cached[(day, canon_model(model))] = (model_total, row["input"] * 8 // 10)
    return days, cached


def token_row(total):
    output = total // 12
    return {"tokens": total, "input": total - output, "output": output}


class DemoHandler(Handler):
    window_controls = False

    def load_history(self):
        now = datetime.now().astimezone()
        days, _ = demo_usage(now.date())
        return {"lastUpdated": int(now.timestamp() * 1_000), "days": days}

    def load_quotas(self):
        now = datetime.now().astimezone()
        details = [
            ("5 小时额度", "burst", 68, timedelta(hours=2)),
            ("每周额度", "weekly", 43, timedelta(days=3, hours=9)),
        ]
        return {
            "providers": [{
                "provider_id": "codex",
                "provider_name": "Codex",
                "fetched_at": now.isoformat(timespec="seconds"),
                "provider_details": [
                    {"name": name, "window_kind": kind, "used_percent": used,
                     "next_reset_time": (now + reset).isoformat(timespec="seconds")}
                    for name, kind, used, reset in details
                ],
            }],
        }

    def get_codex_snapshot(self, today):
        _, cached = demo_usage(date.fromisoformat(today))
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        return {"state": "current", "checked_at": now, "delta": 0}, cached


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Loopback port. The default assigns a free port.")
    parser.add_argument("--open", action="store_true", help="Open the demo in the default browser.")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")

    with ThreadingHTTPServer(("127.0.0.1", args.port), DemoHandler) as server:
        url = f"http://127.0.0.1:{server.server_port}/?demo=1"
        print(f"Synthetic data demo: {url}", flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
