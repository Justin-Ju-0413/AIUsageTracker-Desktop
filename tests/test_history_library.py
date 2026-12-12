import csv
import json
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import dashboard as app


DAY = "2026-01-01"
NEXT = "2026-01-02"


def source(total=100):
    return {"days": {DAY: {"codex": {"sample": {"tokens": total, "input": total, "output": 0}}}},
            "recent": ["private-event"], "quota": {"secret": "private-quota"},
            "fileOffsets": {"codex": {"private-path": 33}}}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "input.json"
        self.origin = "http://127.0.0.1:8765"
        self.now = datetime(2026, 2, 1, 12).timestamp()
        self.history = source()
        self.cache = {(DAY, "sample"): (100, 80)}
        self.library = self.open()

    def open(self, filename=None):
        return app.HistoryLibrary(self.root, filename or self.path, self.origin, load=lambda: self.history,
                                  cache=lambda: self.cache, clock=lambda: self.now)

    def test_automatic_dedup_toggle_restart_and_path_isolation(self):
        self.assertTrue(self.library.status()["auto"])
        first = self.library.backup(automatic=True)
        self.history["lastUpdated"] = 123
        self.history["recent"] = ["private-extra"]
        self.assertIsNone(self.library.backup(automatic=True))
        self.assertEqual(self.open().status()["backups"][0]["id"], first)
        self.assertNotIn(b"private-", self.library.path.read_bytes())
        self.library.set_auto(False)
        self.history = source(42)
        later = self.open()
        self.assertFalse(later.status()["auto"])
        self.assertIsNone(later.backup(automatic=True))
        self.assertIsNotNone(later.backup())
        self.assertEqual([x["kind"] for x in self.library.status()["backups"]], ["manual","auto"])
        self.assertEqual(self.open(self.root/"different.json").status()["backups"], [])

    def test_retention_preserves_manual_daily_and_active_snapshots(self):
        manual = self.library.backup()
        self.history = source(111)
        active = self.library.backup(automatic=True)
        self.history = {"days": {}}
        self.library.preview(active, self.library.preview(active)["stamp"])
        for i in range(40):
            self.now += 86400
            self.history = source(200+i)
            self.library.backup(automatic=True)
        items = self.library.status()["backups"]
        self.assertEqual(len(items), 32)
        self.assertEqual({i["id"] for i in items[-2:]}, {active,manual})
        for i in range(31):
            self.now += 60
            self.history = source(500+i)
            self.library.backup(automatic=True)
        items = self.library.status()["backups"]
        self.assertEqual([i["tokens"] for i in items[:24]], list(range(530,506,-1)))
        self.assertEqual(len(items),55)

    def test_empty_partial_corrupt_or_invalid_history_does_not_replace_a_backup(self):
        first = self.library.backup()
        for bad in ({"days": {}}, {"_error":"missing"}, {"days": {"bad": {}}},
                    source(-12), {"days": {DAY: {"codex": {"sample": {"tokens": True}}}}}):
            self.history = bad
            with self.assertRaises(app.LibraryError):
                self.library.backup(automatic=True)
        self.assertEqual([i["id"] for i in self.library.status()["backups"]], [first])

    def test_missing_only_restore_keeps_new_rows_and_gives_priority_to_live_zero(self):
        self.history["days"][DAY]["workbuddy-cn"] = {"DeepSeek Flash": {"tokens": 33}}
        self.history["days"][NEXT] = {"codex": {"older": {"tokens": 60}}}
        item = self.library.backup()
        self.history = {"days": {DAY: {"workbuddy": {"DeepSeek-V4.1-Flash": {"tokens": 0}},
                                        "new": {"later": {"tokens": 22}}}}}
        baseline = json.dumps(self.history)
        preview = self.library.preview(item)
        self.assertEqual((preview["add"]["rows"], preview["add"]["tokens"], preview["conflicts"]), (2,160,1))
        self.assertIsNone(self.library.status()["lastRecovery"])
        self.library.preview(item, preview["stamp"])
        restored = self.open()
        view, (_, cached), count = restored.view(self.history, None)
        self.assertEqual(count, 2)
        self.assertEqual(cached[DAY,"sample"], (100,80))
        self.assertEqual(view["days"][DAY]["workbuddy"][app.canon_model("DeepSeek Flash")]["tokens"], 0)
        self.assertEqual(view["days"][DAY]["new"]["later"]["tokens"], 22)
        self.assertEqual(json.dumps(self.history), baseline)
        self.assertEqual(set(app.sync_snapshots(self.history)), {DAY})
        self.assertEqual(restored.preview(item)["add"]["rows"],0)
        self.history["days"][DAY]["codex"] = {"sample": {"tokens": 70}}
        view, _, count = restored.view(self.history,None)
        self.assertEqual((view["days"][DAY]["codex"]["sample"]["tokens"],count),(70,1))
        restored.undo(restored.status()["lastRecovery"])
        self.assertEqual(restored.view(self.history,None), (self.history,None,0))
        self.assertEqual(len(restored.status()["backups"]),1)

    def test_reject_stale_preview_and_undo_in_reverse_order(self):
        first = self.library.backup()
        self.history = {"days": {NEXT: {"agent": {"extra": {"tokens": 27}}}}}
        second = self.library.backup()
        stale = self.library.preview(first)["stamp"]
        self.history = {"_error":"invalid", "days":{}}
        with self.assertRaisesRegex(app.LibraryError,"重新预览"):
            self.library.preview(first, stale)
        for item in [first,second]:
            preview = self.library.preview(item)
            self.assertTrue(preview["damaged"])
            self.library.preview(item, preview["stamp"])
            with self.assertRaises(app.LibraryError):
                self.library.preview(item, preview["stamp"])
        last = self.library.status()["lastRecovery"]
        with self.assertRaises(app.LibraryError):
            self.library.undo(last-1)
        self.assertEqual(self.library.view(self.history, None)[2], 2)
        self.library.undo(last)
        self.assertEqual(self.library.view(self.history, None)[2], 1)

    def test_tamper_blocks_preview_apply_and_export(self):
        item = self.library.backup()
        self.history = {"days": {}}
        stamp = self.library.preview(item)["stamp"]
        with self.library.connect() as db:
            db.execute("UPDATE snapshots SET payload=?", (b"[]",))
        self.assertFalse(self.library.status()["backups"][0]["valid"])
        for op in (lambda:self.library.preview(item), lambda:self.library.preview(item,stamp),
                   lambda:self.library.export("json",{"backup":item})):
            with self.assertRaisesRegex(app.LibraryError, "校验失败"):
                op()
        self.assertFalse(self.library.exports.exists())

    def test_export_preserves_null_zero_unicode_and_prevents_csv_formulas(self):
        self.history["days"][NEXT] = {"=2+2": {" +恶意,名称": {"tokens": 0}}}
        item = self.library.backup()
        result = self.library.export("json", {"backup":item})
        self.assertEqual((result["rows"], result["tokens"]), (2,100))
        text = (self.library.exports/result["name"]).read_text(encoding="utf8")
        self.assertNotIn("private-",text)
        first, second = json.loads(text)
        self.assertEqual((first["input"],first["cached_input"],first["uncached_input"],first["output"]),
                         (100,80,20,0))
        self.assertIsNone(second["input"])
        self.assertEqual(second["source_id"], "=2+2")
        file = self.library.exports / self.library.export("csv",{})["name"]
        self.assertTrue(file.read_bytes().startswith(b"\xef\xbb\xbf"))
        with file.open(encoding="utf-8-sig",newline="") as stream:
            entries = list(csv.DictReader(stream))
        self.assertEqual(entries[1]["model"], "'+恶意,名称")
        self.assertEqual(entries[1]["source_id"], "'=2+2")
        self.assertEqual((entries[1]["tokens"],entries[1]["cached_input"]), ("0",""))
        selected = self.library.export("json", {"start":DAY,"end":NEXT,"source":"codex","model":"sample"})
        self.assertNotEqual(selected["name"], result["name"])
        self.assertEqual(selected["rows"], 1)
        with self.assertRaises(ValueError):
            self.library.export("../../bad",{})
        with self.assertRaises(ValueError):
            self.library.export("json",{"path":"arbitrary"})

    def test_real_worker_runs_at_startup_and_can_stop(self):
        done = threading.Event()
        save = self.library.backup
        self.cache.clear()
        class Report:
            def wait(inner, timeout):
                self.assertLessEqual(timeout, 35)
                self.cache[DAY, "sample"] = (100,80)
        def signal(automatic=False):
            save(automatic)
            done.set()
        with patch.object(self.library,"backup",side_effect=signal):
            self.library.start(Report())
            try:
                self.assertTrue(done.wait(4))
            finally:
                self.library.stop_event.set()
        saved = self.library.status()["backups"][0]
        self.assertEqual(saved["kind"], "auto")
        with self.library.connect() as db:
            rows = self.library.snapshot(db,saved["id"])
        self.assertEqual(rows[DAY,"codex","sample"]["cached_input"],80)

    def test_failed_export_never_publishes_a_partial_file(self):
        with patch.object(app.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.library.export("csv", {})
        self.assertEqual(list(self.library.exports.iterdir()), [])

    def test_loopback_api_protects_writes_and_shows_restored_rows_in_local_analytics(self):
        class BrowserHandler(app.Handler):
            window_controls = False

            def load_history(inner):
                return self.history

            def load_quotas(inner):
                return {"providers":[]}

        server = ThreadingHTTPServer(("127.0.0.1",0),BrowserHandler)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        server.library = self.open()
        threading.Thread(target=server.serve_forever,kwargs={"poll_interval":.01},daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, data=None, **overrides):
            client = HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            try:
                headers = {"Origin":self.origin, "Content-Type":"application/json",
                           "X-Library-Token":server.library.token, **overrides}
                client.request("GET" if data is None else "POST", path,
                               json.dumps(data) if data is not None else None,headers)
                result = client.getresponse()
                return result.status,json.load(result)
            finally:
                client.close()

        status, state = request("/library/status")
        self.assertEqual((status,state["token"]), (200,server.library.token))
        self.assertEqual(request("/library/status",Origin="https://other.example")[0],403)
        for headers in ({"Host":"other.example"},{"Origin":"https://other.example"},{"X-Library-Token":"bad"}):
            self.assertEqual(request("/library/backup",{},**headers)[0],403)
        self.assertFalse(server.library.status()["backups"])
        self.assertEqual(request("/library/settings",{"auto":"false"})[0],400)
        self.assertEqual(request("/library/settings",{"auto":False})[0],200)
        self.assertEqual(request("/library/backup",{"path":"no"})[0],400)
        _, item = request("/library/backup",{})
        self.history = {"_error":"missing","days":{}}
        status, missing = request("/analytics.json")
        self.assertEqual((status,missing["library_enabled"]),(503,True))
        status, preview = request("/library/preview",item)
        self.assertEqual((status,preview["add"]["tokens"]),(200,100))
        self.assertEqual(request("/library/restore",item)[0],400)
        self.assertEqual(request("/library/restore",dict(item,stamp="a"*64))[0],409)
        self.assertEqual(request("/library/restore",dict(item,stamp=preview["stamp"]))[0],200)
        status, data = request("/analytics.json")
        self.assertEqual((status,data["recovered_rows"]),(200,1))
        _, day = request(f"/analytics.json?start={DAY}&end={DAY}")
        row = day["days"][0]["rows"][0]
        self.assertEqual((row["tokens"],row["cached_input"]),(100,80))
        self.assertEqual(request("/library/export",{"format":"csv","selection":{"backup":item["id"]}})[0],200)
        self.assertEqual(request("/library/open",{"file":"private"})[0],400)
        with patch.object(app.os,"startfile",create=True) as start:
            if app.os.name == "nt":
                self.assertEqual(request("/library/open",{})[0],200)
                start.assert_called_once_with(server.library.exports)
        last = request("/library/status")[1]["lastRecovery"]
        self.assertEqual(request("/library/undo",{"id":last})[0],200)
        self.assertEqual(request("/analytics.json")[0],503)


if __name__ == "__main__":
    unittest.main()
