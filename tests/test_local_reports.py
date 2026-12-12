import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
import dashboard as app


class LocalReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.now = datetime(2024, 3, 4, 10)
        self.history = {"days": {}}
        self.cache = {}
        self.library = self.open()

    def open(self, source="input.json"):
        return app.HistoryLibrary(self.base, self.base/source, "http://127.0.0.1:1234",
                                  lambda: self.history, lambda: self.cache, lambda: self.now.timestamp())

    def add(self, day, tokens, model="test", source="codex", cached=None):
        rows = self.history["days"].setdefault(day, {}).setdefault(source, {})
        rows[model] = {"tokens":tokens, "input":tokens, "output":0}
        if cached is not None:
            self.cache[day, model] = (tokens, cached)

    def test_closed_periods_cross_year_and_leap_month(self):
        self.assertEqual(list(app.report_windows("week",date(2025,1,6),2)),
                         [("2024-12-30","2025-01-05"),("2024-12-23","2024-12-29")])
        self.assertEqual(list(app.report_windows("month",self.now.date(),2)),
                         [("2024-02-01","2024-02-29"),("2024-01-01","2024-01-31")])
        self.add("2024-03-04",1000)
        self.library.make_reports()
        self.assertIsNone(self.library.reports("week")["report"])
        self.assertIsNone(self.library.reports("month")["report"])

    def test_daily_change_peak_model_ranking_cache_coverage_and_outliers(self):
        self.add("2024-02-19",100)
        self.add("2024-02-26",100,cached=80)
        self.add("2024-02-27",30)
        self.add("2024-02-27",70,model="other",source="agent")
        self.add("2024-02-28",0)
        self.add("2024-02-29",600,cached=480)
        self.add("2024-03-04",9000)
        self.library.make_reports()
        report = self.library.reports("week")["report"]
        self.assertEqual((report["days"],report["recorded"],report["tokens"]), (7,4,800))
        self.assertEqual((report["average"],report["priorDays"],report["change"]), (200,1,1))
        self.assertEqual(report["models"][0], {"name":"test","tokens":730})
        self.assertEqual(report["sources"][1], {"name":"agent","tokens":70})
        self.assertEqual(report["peak"],{"date":"2024-02-29","tokens":600})
        self.assertEqual((report["cached"],report["verifiedInput"],report["cacheShare"]), (560,700,0.8))
        self.assertEqual([(x["tokens"],x["high"]) for x in report["anomalies"]], [(0,False),(600,True)])
        self.assertEqual(self.library.reports("month")["report"]["days"],29)

    def test_zero_baseline_unknown_cache_missing_coverage_and_insufficient_observations(self):
        self.add("2024-02-19",0)
        self.add("2024-02-26",25,cached=26)
        self.add("2024-02-28",25)
        self.library.make_reports()
        report=self.library.reports("week")["report"]
        self.assertIsNone(report["change"])
        self.assertIsNone(report["cacheShare"])
        self.assertIsNone(report["cached"])
        self.assertIsNone(report["median"])
        self.assertEqual(report["anomalies"],[])
        self.assertEqual(report["peak"]["date"],"2024-02-28")

    def test_backfill_idempotence_corrections_and_independent_toggles(self):
        for count in range(15):
            self.add((self.now.date()-timedelta(days=7*count+1)).isoformat(),100)
        self.library.automation({"auto":False,"month":False})
        self.library.make_reports()
        weekly=self.library.reports("week")
        self.assertEqual(len(weekly["dates"]),12)
        self.assertFalse(self.open().reports("month")["enabled"])
        self.assertIsNone(self.open().reports("month")["report"])
        self.assertIsNone(self.open("elsewhere.json").reports("week")["report"])
        self.now += timedelta(hours=1)
        self.library.make_reports()
        self.assertEqual(self.library.reports("week"),weekly)
        self.add("2024-03-03",80)
        self.library.make_reports()
        self.assertEqual(self.library.reports("week")["report"]["tokens"],80)
        self.assertTrue(self.library.action("/library/generate",{"kind":"month"})["report"])
        self.assertFalse(self.library.automation()["month"])
        self.history={"_error":"error"}
        with self.assertRaises(app.LibraryError):
            self.library.make_reports()
        self.assertEqual(self.library.reports("week")["report"]["tokens"],80)

    def test_reports_follow_local_recovery_and_validate_before_export(self):
        self.add("2024-02-26",80,model="[fixture](url)<b>",cached=0)
        self.add("2024-02-27",20)
        self.history["recent"]=["private-event"]
        backup=self.library.backup()
        self.history["days"].pop("2024-02-27")
        self.library.preview(backup,self.library.preview(backup)["stamp"])
        self.library.make_reports()
        target={"kind":"week","first":"2024-02-26"}
        report=self.library.action("/library/reports",target)["report"]
        self.assertEqual(report["tokens"],100)
        self.assertEqual(report["cacheShare"],0)
        path=self.library.exports/self.library.action("/library/report-export",target)["name"]
        content=path.read_text(encoding="utf-8")
        self.assertIn("100 Token",content)
        self.assertNotIn("[fixture](url)",content)
        self.assertNotIn("private-event",content)
        self.library.undo(self.library.status()["lastRecovery"])
        self.library.make_reports()
        self.assertEqual(self.library.reports("week")["report"]["tokens"],80)
        with self.library.connect() as db:
            db.execute("UPDATE reports SET payload=?", (b"{}",))
        with self.assertRaises(app.LibraryError):
            self.library.action("/library/report-export",target)
        with self.assertRaises(ValueError):
            self.library.action("/library/report-export",dict(target,path="unsafe"))
        with self.assertRaises(ValueError):
            self.library.action("/library/generate",{"kind":"year"})
        self.library.make_reports()
        self.assertEqual(len(self.library.reports("week")["dates"]),1)

    def test_worker_generates_when_backup_is_off_and_keeps_disabled_month_empty(self):
        self.add("2024-02-27", 100)
        self.library.automation({"auto":False,"month":False})
        ready=threading.Event()
        original=self.library.make_reports
        def emit():
            original()
            ready.set()
        with patch.object(self.library,"make_reports",side_effect=emit):
            self.library.start()
            try:
                self.assertTrue(ready.wait(4))
            finally:
                self.library.stop_event.set()
                self.library.worker.join(timeout=2)
        self.assertFalse(self.library.status()["backups"])
        self.assertEqual(self.library.reports("week")["report"]["tokens"],100)
        self.assertFalse(self.library.reports("month")["dates"])


if __name__ == "__main__":
    unittest.main()
