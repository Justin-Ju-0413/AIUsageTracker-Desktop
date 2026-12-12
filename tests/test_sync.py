import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import dashboard


DAY = "2026-01-02"
SPAN = (date.fromisoformat(DAY), date.fromisoformat(DAY))
OWNER = "05bc9a53-998f-43e8-9a80-fddf696ad6fd"


class PilotService:
    """One authenticated account with independent device snapshots."""

    def __init__(self, owner=OWNER, access="fixture-access"):
        self.owner = owner
        self.access = access
        self.days = {}
        self.devices = {}
        self.calls = []
        self.offline = False
        self.drop_next_push_receipt = False
        self.exchanges = []

    def authorization_url(self, callback, challenge):
        self.challenge = challenge
        return "https://pilot.example/authorize"

    def exchange(self, code, verifier):
        self.exchanges.append((code, verifier))
        return {"user": {"id": self.owner}, "access_token": self.access,
                "refresh_token": "fixture-refresh", "expires_in": 3600}

    def refresh(self, token):
        assert token == "fixture-refresh"
        self.access = "renewed-access"
        return {"user": {"id": self.owner}, "access_token": self.access,
                "refresh_token": "renewed-refresh", "expires_in": 3600}

    def logout(self, access):
        pass

    def rpc(self, name, payload, access):
        self.calls.append(name)
        if access != self.access:
            raise dashboard.SyncRequestError(401)
        if self.offline:
            raise dashboard.SyncRequestError(503)
        if name == "sync_register_v1":
            self.devices[payload["device"]] = payload["label"]
            return None
        if name == "sync_push_v1":
            receipts = self.push(payload)
            if self.drop_next_push_receipt:
                self.drop_next_push_receipt = False
                raise dashboard.SyncRequestError()
            return receipts
        if name != "sync_pull_v1":
            raise AssertionError(name)
        cursor = (payload["after_day"] or "", payload["after_device"] or "")
        begin, end = payload["first_day"], payload["last_day"]
        entries = [{"day": day, "device_id": device, "rows": rows}
                   for (day, device), (_, rows) in sorted(self.days.items())
                   if begin <= day <= end and (day, device) > cursor]
        devices = [
            {"device_id": device, "label": label, "last_sync": None,
             "first_day": min((day for day, identifier in self.days if identifier == device), default=None)}
            for device, label in self.devices.items()
        ]
        return {"days": entries[:dashboard.SYNC_PAGE_SIZE], "devices": devices}

    def push(self, payload):
        receipts = []
        for snapshot in payload["snapshots"]:
            key = snapshot["day"], payload["device"]
            revision, rows = self.days.get(key, (0, []))
            if revision == snapshot["revision"] and rows != snapshot["rows"]:
                revision, rows = revision + 1, snapshot["rows"]
                self.days[key] = revision, rows
            receipts.append({"day": key[0], "revision": revision, "accepted": rows == snapshot["rows"]})
        return receipts


def source(total):
    return {"days": {DAY: {"codex": {"fixture": {"tokens": total, "input": None}}}}}


def credentials():
    return {"owner": OWNER, "access": "fixture-access", "refresh": "fixture-refresh", "expires": time.time() + 3600}


class SyncTests(unittest.TestCase):
    def setUp(self):
        path = tempfile.TemporaryDirectory()
        self.addCleanup(path.cleanup)
        self.path = Path(path.name)
        self.cloud = PilotService()

    def controller(self, history, *, origin="http://127.0.0.1:8765", browser=None, db_path=None):
        cache = dashboard.SyncStore(db_path or self.path / f"{uuid4()}.sqlite3", protect=lambda value, encrypt: value)
        return dashboard.SyncController(cache, self.cloud, origin, lambda: history, browser or (lambda url: True))

    def sign_in(self, controller, label):
        controller.session = credentials()
        self.assertTrue(controller.enable(label))
        controller.range = SPAN

    def tokens(self, controller, device="all"):
        result = controller.analytics(SPAN, device)
        return sum(row["tokens"] for row in result["days"][0]["rows"])

    def test_two_devices_use_cloud_totals_with_no_local_double_counting(self):
        local_a, local_b = source(100), source(200)
        a, b = self.controller(local_a), self.controller(local_b)
        a.synchronize()
        self.assertEqual(self.cloud.calls, [])
        self.sign_in(a, "A")
        self.sign_in(b, "B")
        a.synchronize()
        b.synchronize()
        a.synchronize()
        self.assertEqual(self.tokens(a), 300)
        self.assertEqual(self.tokens(a, a.store.identity()[0]), 100)
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)

        local_a["days"][DAY]["codex"]["fixture"]["tokens"] = 80
        a.synchronize()
        self.assertEqual(self.tokens(a), 280)
        self.assertIsNone(a.analytics(SPAN, "all")["days"][0]["rows"][0]["input"])
        a.synchronize()
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 3)

    def test_restart_replays_committed_upload_after_lost_receipt(self):
        db_path = self.path / "client.sqlite3"
        client = self.controller(source(100), db_path=db_path)
        self.sign_in(client, "Pilot PC")
        device, _ = client.store.identity()
        expected_days = {(DAY, device): (1, dashboard.sync_snapshots(source(100))[DAY])}

        self.cloud.drop_next_push_receipt = True
        client.synchronize()
        self.assertEqual(self.cloud.days, expected_days)
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 1)
        self.assertEqual(client.status()["phase"], "offline")
        self.assertEqual(client.store.uploads(OWNER), {})
        client.stop()

        restarted = self.controller(source(100), db_path=db_path)
        self.assertTrue(restarted.enabled)
        self.assertEqual(restarted.store.identity()[0], device)
        restarted.range = SPAN
        restarted.synchronize()
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)
        self.assertEqual(self.cloud.days, expected_days)
        revision, accepted_hash, conflict = restarted.store.uploads(OWNER)[DAY]
        self.assertEqual(revision, 1)
        self.assertTrue(accepted_hash)
        self.assertIsNone(conflict)
        self.assertEqual(self.tokens(restarted), 100)

        restarted.synchronize()
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)
        self.assertEqual(self.tokens(restarted), 100)

    def test_offline_range_keeps_cache_and_recovered_connection_pushes_changes(self):
        local = source(100)
        a = self.controller(local)
        self.sign_in(a, "Offline")
        a.synchronize()
        local["days"][DAY]["codex"]["fixture"]["tokens"] = 80
        self.cloud.offline = True
        a.synchronize()
        self.assertEqual(a.status()["phase"], "offline")
        self.assertGreater(a.status()["retryAt"], 0)
        self.assertEqual(self.tokens(a), 100)
        self.cloud.offline = False
        a.retry_at = 0
        a.synchronize()
        self.assertEqual(self.tokens(a), 80)

        local["days"][DAY] = {}
        a.synchronize()
        self.assertEqual(self.tokens(a), 80)
        original_id = a.store.identity()[0]
        self.assertTrue(a.logout())
        self.assertIsNone(a.analytics(SPAN, "all"))
        self.assertEqual(a.store.session(), (None, False))
        self.assertIsNone(a.store.read_range(OWNER, SPAN, "all"))
        self.assertEqual(a.store.identity()[0], original_id)

    def test_conflict_survives_edits_restart_and_equal_totals_until_all_fields_match(self):
        local = source(100)
        a = self.controller(local)
        self.sign_in(a, "A")
        a.synchronize()
        identifier = a.store.identity()[0]
        latest = dashboard.sync_snapshots(source(160))[DAY]
        self.cloud.days[(DAY, identifier)] = (2, latest)
        local["days"][DAY]["codex"]["fixture"]["tokens"] = 80
        a.synchronize()
        a.synchronize()
        self.assertEqual(self.tokens(a), 160)
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)
        local["days"][DAY]["codex"]["fixture"]["tokens"] = 90
        a.stop()
        a = self.controller(local, db_path=a.store.path)
        self.assertIsNone(a.range)
        a.synchronize()
        self.assertEqual(self.tokens(a), 160)
        self.assertTrue(a.store.uploads(OWNER)[DAY][2])
        local["days"][DAY]["codex"]["fixture"].update(tokens=160, input=100)
        a.synchronize()
        self.assertTrue(a.store.uploads(OWNER)[DAY][2])
        local["days"][DAY] = source(160)["days"][DAY]
        self.cloud.offline = True
        a.synchronize()
        self.assertTrue(a.store.uploads(OWNER)[DAY][2])
        self.cloud.offline, a.retry_at = False, 0
        a.synchronize()
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)
        self.assertIsNone(a.store.uploads(OWNER)[DAY][2])
        self.assertFalse(a.status()["error"])
        local["days"][DAY] = source(120)["days"][DAY]
        a.synchronize()
        self.assertEqual(self.tokens(a), 120)
        self.assertEqual(self.cloud.days[DAY, identifier][0], 3)

    def test_invalid_and_oversized_days_never_replace_cloud_or_block_other_days(self):
        local = source(100)
        a = self.controller(local)
        self.sign_in(a, "One")
        a.synchronize()
        device = a.store.identity()[0]
        for index, damaged in enumerate((
            {}, {"codex": {"broken": {}}}, {"codex": {"bad": {"tokens": -1}}},
            {"codex": {"bad": {"tokens": 42, "output": "unknown"}}},
            {"codex": {str(i): {"tokens": 1} for i in range(4097)}},
            {"codex": {str(i) + "a" * 180: {"tokens": 1} for i in range(1100)}},
        )):
            with self.subTest(case=index):
                local["days"][DAY] = damaged
                local["days"]["2026-01-01"] = source(index)["days"][DAY]
                a.synchronize()
                self.assertTrue(a.status()["error"])
                self.assertEqual(a.status()["phase"], "idle")
                self.assertEqual(self.tokens(a), 100)
                self.assertEqual(self.cloud.days["2026-01-01", device][1][0]["tokens"], index)
        local.clear()
        a.synchronize()
        self.assertIn("不可读", a.status()["error"])
        self.assertEqual(self.tokens(a), 100)

    def test_malformed_download_cannot_replace_cache_or_resolve_a_conflict(self):
        local = source(10)
        a = self.controller(local)
        self.sign_in(a, "A")
        a.synchronize()
        device = a.store.identity()[0]
        rows = dashboard.sync_snapshots(source(20))[DAY]
        self.cloud.days[DAY, device] = 2, rows + rows
        local["days"][DAY] = source(15)["days"][DAY]
        a.synchronize()
        self.assertEqual(a.status()["phase"], "offline")
        self.assertEqual(self.tokens(a), 10)
        self.assertTrue(a.store.uploads(OWNER)[DAY][2])

    def test_issue_details_are_device_local_and_exclusive_to_the_preview(self):
        local = source(100)
        a, b = self.controller(local), self.controller(source(200))
        self.sign_in(a, "A")
        self.sign_in(b, "B")
        a.synchronize()
        b.synchronize()
        device = a.store.identity()[0]
        self.cloud.days[DAY, device] = 2, dashboard.sync_snapshots(source(160))[DAY]
        local["days"][DAY] = source(80)["days"][DAY]
        a.range = None
        a.synchronize()
        self.assertEqual(a.status()["issueCount"], 1)
        self.assertNotIn("issues", a.status())
        preview = a.status(preview=True)
        self.assertEqual(preview["issues"], [{
            "day": DAY, "localTokens": 80, "cloudTokens": 160, "delta": -80,
            "reason": "conflict", "receivedAt": preview["receivedAt"],
        }])
        self.assertEqual(self.tokens(a), 360)
        self.assertEqual(b.status(preview=True)["issues"], [])
        a.stop()
        restored = self.controller(local, db_path=a.store.path)
        self.assertEqual(restored.status(preview=True)["issues"], preview["issues"])
        restored.logout()
        self.assertNotIn("issues", restored.status(preview=True))
        self.assertEqual(restored.status()["issueCount"], 0)

    def test_offline_issues_distinguish_zero_unknown_pending_and_damaged(self):
        local = source(0)
        client = self.controller(local)
        self.sign_in(client, "A")
        client.synchronize()
        local["days"][DAY] = source(5)["days"][DAY]
        local["days"]["2026-01-03"] = source(0)["days"][DAY]
        local["days"]["2026-01-01"] = source(-1)["days"][DAY]
        self.cloud.offline = True
        client.synchronize()
        new, changed, invalid = client.status(True)["issues"]
        self.assertEqual((new["reason"], new["localTokens"], new["cloudTokens"], new["delta"]),
                         ("pending", 0, None, None))
        self.assertIsNone(new["receivedAt"])
        self.assertEqual((changed["day"], changed["cloudTokens"], changed["delta"]), (DAY, 0, 5))
        self.assertEqual((invalid["reason"], invalid["localTokens"]), ("invalid", None))
        self.cloud.offline, client.retry_at = False, 0
        client.synchronize()
        self.assertEqual([i["reason"] for i in client.status(True)["issues"]], ["invalid"])

    def test_rename_queues_latest_label_across_restart_without_reuploading(self):
        a, b = self.controller(source(100)), self.controller(source(200))
        self.sign_in(a, "A")
        self.sign_in(b, "B")
        a.synchronize()
        b.synchronize()
        before = dict(self.cloud.days)
        device = a.store.identity()[0]
        self.cloud.offline = True
        for name in ("First", "  书房电脑  "):
            self.assertTrue(a.rename(name))
            self.assertEqual(a.status()["label"], name.strip())
            self.assertTrue(a.status()["renamePending"])
        a.synchronize()
        self.assertEqual(self.cloud.devices[device], "A")
        self.assertEqual(a.status()["devices"][0]["label"], "书房电脑")
        a.stop()
        a = self.controller(source(100), db_path=a.store.path)
        self.assertTrue(a.status()["renamePending"])
        self.assertEqual(a.status()["label"], "书房电脑")
        self.cloud.offline = False
        a.synchronize()
        self.assertFalse(a.status()["renamePending"])
        b.synchronize()
        self.assertEqual({d["device_id"]: d["label"] for d in b.status()["devices"]},
                         {device: "书房电脑", b.store.identity()[0]: "B"})
        self.assertEqual(self.tokens(b), 300)
        self.assertEqual(self.cloud.days, before)
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), 2)

    def test_rename_during_registration_is_not_cleared_by_an_older_ack(self):
        a = self.controller(source(100))
        self.sign_in(a, "A")
        send = self.cloud.rpc

        def edit_while_sending(name, payload, access):
            if name == "sync_register_v1":
                self.assertTrue(a.rename("B"))
            return send(name, payload, access)

        with patch.object(self.cloud, "rpc", side_effect=edit_while_sending):
            a.synchronize()
        self.assertTrue(a.status()["renamePending"])
        self.assertEqual(a.status()["label"], "B")
        a.synchronize()
        self.assertFalse(a.status()["renamePending"])
        self.assertEqual(self.cloud.devices[a.store.identity()[0]], "B")

    def test_migrate_enabled_label_then_logout_drops_pending_name(self):
        a = self.controller(source(100))
        a.store.save_session(credentials(), True)
        with a.store.connect() as db:
            a.store.write(db, "label", "Original")
        a = self.controller(source(100), db_path=a.store.path)
        self.assertEqual(a.status()["label"], "Original")
        self.assertTrue(a.rename("Unsaved"))
        old_token = a.token
        a.logout()
        self.assertNotEqual(a.token, old_token)
        self.assertFalse(a.store.label_pending(OWNER))
        self.assertFalse(a.rename("After logout"))
        self.assertTrue(a.status()["label"].startswith("Windows "))
        a.session = dict(credentials(), owner=str(uuid4()))
        self.assertTrue(a.status(True)["label"].startswith("Windows "))
        self.assertFalse(a.status()["renamePending"])
        self.assertFalse(a.rename("No consent"))

    def test_year_view_reads_all_pages_and_preserves_unrecorded_days(self):
        day = date(2025, 12, 20)
        span = date(2025, 1, 1), date(2025, 12, 31)
        history = {"days": {
            (day - timedelta(days=index)).isoformat(): {"codex": {"fixture": {"tokens": 2}}}
            for index in range(35)
        }}
        controller = self.controller(history)
        self.sign_in(controller, "Calendar")
        controller.range = span
        controller.synchronize()
        view = controller.analytics(span, "all")
        self.assertEqual(len(view["days"]), 365)
        self.assertEqual(sum(item["has_records"] for item in view["days"]), 35)
        self.assertEqual(sum(row["tokens"] for item in view["days"] for row in item["rows"]), 70)
        self.assertEqual(view["history_start"], (day - timedelta(days=34)).isoformat())
        self.assertGreaterEqual(self.cloud.calls.count("sync_pull_v1"), 4)

        for models in history["days"].values():
            models["codex"]["fixture"]["tokens"] = 3
        read_page = self.cloud.rpc
        page_sizes = []

        def interrupt_second_page(name, payload, access):
            if name == "sync_pull_v1" and payload["first_day"] == span[0].isoformat():
                if payload["after_day"]:
                    raise dashboard.SyncRequestError(503)
                page = read_page(name, payload, access)
                self.assertTrue(all(day["rows"][0]["tokens"] == 3 for day in page["days"]))
                page_sizes.append(len(page["days"]))
                return page
            return read_page(name, payload, access)

        with patch.object(self.cloud, "rpc", side_effect=interrupt_second_page):
            controller.synchronize()
        self.assertEqual(page_sizes, [dashboard.SYNC_PAGE_SIZE])
        self.assertEqual(controller.status()["phase"], "offline")
        cached = controller.analytics(span, "all")
        self.assertEqual(cached["days"], view["days"])
        self.assertEqual(cached["history_updated_at"], view["history_updated_at"])

        with patch("dashboard.time.time", return_value=controller.retry_at + 1):
            controller.synchronize()
        recovered = controller.analytics(span, "all")
        self.assertEqual(controller.status()["phase"], "idle")
        self.assertEqual([row["tokens"] for day in recovered["days"] for row in day["rows"]], [3] * 35)
        self.assertGreater(recovered["history_updated_at"], cached["history_updated_at"])

    def test_interrupted_period_keeps_overlapping_recent_days_and_receipts(self):
        today = date.today()
        span = today - timedelta(days=59), today
        recent = dashboard.analytics_range("", today)
        history = {"days": {(today - timedelta(days=i)).isoformat(): source(2)["days"][DAY]
                            for i in range(60)}}
        client = self.controller(history)
        self.sign_in(client, "Overlap")
        client.range = span
        client.synchronize()
        before = [client.store.read_range(OWNER, window, "all") for window in (span, recent)]
        self.assertEqual(sum(rows[0]["tokens"] for _, _, rows in before[0][0]), 120)
        for values in history["days"].values():
            values["codex"]["fixture"]["tokens"] = 3
        read = self.cloud.rpc

        def interrupt(name, payload, access):
            if (name == "sync_pull_v1" and payload["first_day"] == span[0].isoformat()
                    and payload["after_day"]):
                raise dashboard.SyncRequestError(503)
            return read(name, payload, access)

        with patch.object(self.cloud, "rpc", side_effect=interrupt):
            client.synchronize()
        self.assertEqual(client.status()["phase"], "offline")
        self.assertEqual([client.store.read_range(OWNER, window, "all") for window in (span, recent)], before)
        self.assertEqual({r[0] for r in client.store.uploads(OWNER).values()}, {2})
        pushes = self.cloud.calls.count("sync_push_v1")
        client.retry_at = 0
        client.synchronize()
        self.assertEqual(self.cloud.calls.count("sync_push_v1"), pushes)
        self.assertEqual(sum(row["tokens"] for d in client.analytics(span, "all")["days"] for row in d["rows"]), 180)
        self.assertEqual(client.analytics(span, "all")["history_updated_at"],
                         client.analytics(recent, "all")["history_updated_at"])

    def test_late_pull_cannot_repopulate_cache_after_logout_and_same_account_login(self):
        client = self.controller(source(100))
        self.sign_in(client, "First")
        read = self.cloud.rpc

        def switch_session(name, payload, access):
            page = read(name, payload, access)
            if name == "sync_pull_v1" and payload["first_day"] == DAY:
                client.logout()
                self.sign_in(client, "Second")
            return page

        with patch.object(self.cloud, "rpc", side_effect=switch_session):
            client.synchronize()
        self.assertEqual(client.status()["devices"], [])
        self.assertIsNone(client.store.read_range(OWNER, SPAN, "all"))
        self.assertEqual(client.status()["phase"], "idle")

    def test_restart_refreshing_only_overview_does_not_mix_an_older_calendar(self):
        today = date.today()
        span = today - timedelta(days=59), today
        recent = dashboard.analytics_range("", today)
        local = {"days": {(today - timedelta(days=i)).isoformat(): source(2)["days"][DAY]
                          for i in range(60)}}
        client = self.controller(local)
        self.sign_in(client, "Original")
        client.range = span
        client.synchronize()
        before = client.analytics(span, "all")
        device = client.store.identity()[0]
        client.stop()
        for day in local["days"].values():
            day["codex"]["fixture"]["tokens"] = 3
        restored = self.controller(local, db_path=client.store.path)
        restored.synchronize()
        self.assertEqual(sum(row["tokens"] for day in restored.analytics(recent, "all")["days"]
                             for row in day["rows"]), 90)
        self.cloud.offline = True
        for scope in ("all", device):
            cached = restored.analytics(span, scope)
            self.assertEqual(cached["days"], before["days"])
            self.assertEqual(cached["history_updated_at"], before["history_updated_at"])
        restored.synchronize()
        self.assertEqual(restored.analytics(span, "all")["days"], before["days"])
        self.cloud.offline, restored.retry_at = False, 0
        restored.synchronize()
        self.assertEqual(sum(row["tokens"] for day in restored.analytics(span, "all")["days"]
                             for row in day["rows"]), 180)
        restored.logout()
        self.assertIsNone(restored.store.read_range(OWNER, span, "all"))

    def test_heatmap_cache_rotates_on_success_without_losing_calendar_or_other_owners(self):
        cache = self.controller(source(10)).store
        other = str(uuid4())
        today = date.today()
        def store_window(owner, end, size):
            span = end - timedelta(days=size-1), end
            cache.apply_ranges(owner, [(span, [], [])], "2026-12-12T12:00:00Z", [], span)
            return span
        calendar = store_window(OWNER, date(2023,12,31), 365)
        for size in (365,90):
            with self.subTest(days=size):
                old_end = today - timedelta(days=1)
                if (old_end - timedelta(days=size-1)).strftime("%m-%d") == "01-01":
                    old_end -= timedelta(days=1)
                old = store_window(OWNER, old_end, size)
                store_window(other, old_end, size)
                current = store_window(OWNER, today, size)
                with cache.connect() as db:
                    rows = set(db.execute("SELECT owner,first_day,last_day FROM calendar_cache"))
                def key(owner, span):
                    return owner, span[0].isoformat(), span[1].isoformat()
                self.assertIn(key(OWNER,calendar),rows)
                self.assertIn(key(other,old),rows)
                self.assertIn(key(OWNER,current),rows)
                self.assertNotIn(key(OWNER,old),rows)

    def test_session_renews_once_and_survives_restart(self):
        for near_expiry in (True, False):
            with self.subTest(near_expiry=near_expiry):
                self.cloud = PilotService(access="expired-on-server" if not near_expiry else "fixture-access")
                client = self.controller(source(100))
                self.sign_in(client, "Pilot")
                if near_expiry:
                    client.session["expires"] = time.time() + 10
                with patch.object(self.cloud, "refresh", wraps=self.cloud.refresh) as refresh:
                    client.synchronize()
                    self.assertEqual(self.tokens(client), 100)
                    register_calls = self.cloud.calls.count("sync_register_v1")
                    self.assertEqual(register_calls, 1 if near_expiry else 2)
                    client.stop()
                    restored = self.controller(source(100), db_path=client.store.path)
                    self.assertEqual(restored.session["refresh"], "renewed-refresh")
                    restored.synchronize()
                    self.assertEqual(restored.status()["phase"], "idle")
                    refresh.assert_called_once_with("fixture-refresh")

    def test_invalid_refresh_then_switch_account_clears_cached_devices_and_usage(self):
        client = self.controller(source(100))
        self.sign_in(client, "Account A")
        client.synchronize()
        self.assertEqual(self.tokens(client), 100)
        client.session["expires"] = 0
        with patch.object(self.cloud, "refresh", side_effect=dashboard.SyncRequestError(400)):
            client.synchronize()
        self.assertEqual(client.status()["phase"], "attention")
        self.assertIn("重新", client.status()["error"])
        self.assertEqual(self.tokens(client), 100)
        client.logout()
        self.assertIsNone(client.store.read_range(OWNER, SPAN, "all"))
        self.assertEqual(client.status()["devices"], [])

        self.cloud = PilotService(owner=str(uuid4()), access="account-b-access")
        browser = []
        client = self.controller(source(40), db_path=client.store.path, browser=lambda url: not browser.append(url))
        self.assertTrue(client.login())
        ticket = parse_qs(urlsplit(browser[0]).query)["ticket"][0]
        _, cookie = client.authorize(ticket)
        self.assertTrue(client.complete_login("fixture-valid-code", cookie))
        self.assertTrue(client.enable("Account B"))
        self.assertEqual(client.status()["devices"], [])
        self.assertIsNone(client.analytics(SPAN, "all"))
        client.synchronize()
        self.assertEqual(self.tokens(client), 40)
        self.assertEqual([device["label"] for device in client.status()["devices"]], ["Account B"])

    def test_loopback_login_uses_single_use_ticket_cookie_and_explicit_consent(self):
        browser = []
        class BrowserHandler(dashboard.Handler):
            window_controls = False

        server = ThreadingHTTPServer(("127.0.0.1", 0), BrowserHandler)
        origin = f"http://127.0.0.1:{server.server_port}"
        controller = self.controller(source(100), origin=origin, browser=lambda url: not browser.append(url))
        server.sync = controller
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, body=None, **headers):
            with dashboard.closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as client:
                client.request("GET" if body is None else "POST", path,
                               json.dumps(body) if body is not None else None, headers)
                response = client.getresponse()
                return response.status, dict(response.getheaders()), response.read()

        headers = {"Content-Type": "application/json", "Origin": origin, "X-Sync-Token": controller.token}
        status, _, body = request("/sync/status", Origin="https://wrong.example")
        self.assertEqual(status, 403)
        self.assertNotIn(controller.token.encode(), body)
        self.assertEqual(request("/sync/login", {}, **{**headers, "X-Sync-Token": "bad"})[0], 403)
        self.assertEqual(request("/sync/login", {}, **headers)[0], 202)
        start = urlsplit(browser[0])
        start_path = start.path + "?" + start.query
        self.assertIn("ticket", parse_qs(start.query))
        status, response_headers, _ = request(start_path)
        self.assertEqual(status, 303)
        self.assertEqual(response_headers["Location"], "https://pilot.example/authorize")
        self.assertEqual(request(start_path)[0], 403)
        cookie = response_headers["Set-Cookie"].split(";", 1)[0]
        self.assertIn("HttpOnly", response_headers["Set-Cookie"])
        self.assertEqual(request("/sync/auth/callback?code=fixture-valid-code")[0], 303)
        self.assertEqual(self.cloud.exchanges, [])
        self.assertEqual(request("/sync/auth/callback?code=fixture-valid-code", Cookie=cookie)[0], 303)
        self.assertEqual(len(self.cloud.exchanges), 1)
        status, _, body = request("/sync/status?preview=1")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["preview"]["days"], 1)
        self.assertNotIn(b"fixture-refresh", body)
        self.assertFalse(controller.enabled)
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(request("/sync/rename", {"label": "New"}, **headers)[0], 409)
        self.assertEqual(request("/sync/enable", {"label": "Pilot PC"}, **headers)[0], 202)
        self.assertTrue(controller.enabled)
        for override in ({"X-Sync-Token": "bad"}, {"Origin": "https://wrong.example"}, {"Host": "other"}):
            self.assertEqual(request("/sync/rename", {"label": "Denied"}, **{**headers, **override})[0], 403)
        for label in ("", "  ", "A\n", "B\x7f", "x" * 65, 42, None):
            self.assertEqual(request("/sync/rename", {"label": label}, **headers)[0], 400)
        self.assertEqual(request("/sync/rename", {"label": "New", "device": "other"}, **headers)[0], 400)
        self.assertEqual(request("/sync/rename", {"label": "笔记本"}, **headers)[0], 202)
        result = json.loads(request("/sync/status")[2])
        self.assertEqual(result["label"], "笔记本")
        self.assertTrue(result["renamePending"])
        self.assertEqual(self.cloud.calls, [])
        controller.synchronize()
        status, _, body = request("/sync/analytics?device=all")
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["window_controls"])

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_profile_protection_is_reversible_without_plaintext_storage(self):
        raw = b"synthetic sync token"
        sealed = dashboard.protect_sync_bytes(raw, True)
        self.assertNotIn(raw, sealed)
        self.assertEqual(dashboard.protect_sync_bytes(sealed, False), raw)


class SyncCloudTests(unittest.TestCase):
    def test_github_pkce_and_bearer_token_are_sent_only_to_the_configured_cloud(self):
        requests = []

        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return io.BytesIO(b"{}")

        base = "https://abcdefghijklmnopqrst.supabase.co"
        cloud = dashboard.SyncCloud(base, "sb_publishable_fixture_key_for_tests", Opener())
        params = parse_qs(urlsplit(cloud.authorization_url(
            "http://127.0.0.1:8765/sync/auth/callback", "fixture-challenge"
        )).query)
        self.assertEqual(params["provider"], ["github"])
        self.assertEqual(params["code_challenge_method"], ["s256"])
        cloud.exchange("fixture-code", "fixture-verifier")
        cloud.rpc("sync_register_v1", {"device": "fixture"}, "fixture-access")
        self.assertEqual(requests[0].full_url, base + "/auth/v1/token?grant_type=pkce")
        self.assertEqual(json.loads(requests[0].data)["code_verifier"], "fixture-verifier")
        self.assertIsNone(requests[0].get_header("Authorization"))
        self.assertEqual(requests[1].get_header("Authorization"), "Bearer fixture-access")


if __name__ == "__main__":
    unittest.main()
