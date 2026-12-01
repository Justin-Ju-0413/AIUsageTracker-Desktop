import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay"))
from monitor_backup import install_monitor_archive


SOURCE_COLUMNS = "id, provider_id, fetched_at, requests_percentage, details_json, next_reset_time"
INSERT_SAMPLE = f"INSERT INTO provider_history ({SOURCE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?)"
BASELINE = (
    (1, "codex", 1_790_000_000, 24.5, '{"weekly": {"note": "原始记录"}}', None),
    (2, "codex", 1_790_003_600, None, None, "2026-11-25T03:30:00Z"),
)


class MonitorArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="AI Usage Monitor ")
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / "usage.db"

    def initialize_history(self):
        connection = sqlite3.connect(self.database)
        self.addCleanup(connection.close)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""
            CREATE TABLE provider_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider_id TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                requests_percentage REAL,
                details_json TEXT,
                next_reset_time TEXT
            )
        """)
        connection.executemany(INSERT_SAMPLE, BASELINE)
        connection.commit()
        return connection

    def archived(self, connection):
        return connection.execute(f"SELECT {SOURCE_COLUMNS} FROM provider_history_archive").fetchall()

    def test_missing_database_or_history_table_is_left_alone(self):
        self.assertFalse(install_monitor_archive(self.database))
        self.assertFalse(self.database.exists())

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE providers(name TEXT)")
            connection.execute("INSERT INTO providers VALUES ('codex')")
            connection.commit()
            self.assertFalse(install_monitor_archive(self.database))
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master").fetchall(), [("providers",)])
            self.assertEqual(connection.execute("SELECT name FROM providers").fetchall(), [("codex",)])

    def test_concurrent_and_repeated_install_preserve_exact_samples_once(self):
        connection = self.initialize_history()
        barrier = Barrier(2)

        def install():
            barrier.wait(timeout=5)
            return install_monitor_archive(self.database)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = (pool.submit(install) for _ in range(2))
            self.assertTrue(first.result(timeout=10))
            self.assertTrue(second.result(timeout=10))
        self.assertTrue(install_monitor_archive(self.database))

        self.assertCountEqual(self.archived(connection), BASELINE)
        self.assertCountEqual(connection.execute(f"SELECT {SOURCE_COLUMNS} FROM provider_history").fetchall(), BASELINE)

    def test_update_and_compaction_keep_original_versions_through_vacuum(self):
        connection = self.initialize_history()
        self.assertTrue(install_monitor_archive(self.database))

        refreshed = (*BASELINE[0][:2], 1_790_007_200, *BASELINE[0][3:])
        updated = (1, "codex", 1_790_007_200, 31.75, None, "2026-11-25T03:30:00Z")
        later = (3, "codex", 1_790_010_800, 41.0, "", None)
        with connection:
            connection.execute("UPDATE provider_history SET fetched_at=? WHERE id=1", (refreshed[2],))
            connection.execute("""
                UPDATE provider_history SET requests_percentage=?, details_json=?, next_reset_time=?
                WHERE id=1
            """, updated[3:])
            connection.execute(INSERT_SAMPLE, later)
            connection.execute("DELETE FROM provider_history WHERE id<3")
        connection.execute("VACUUM")
        with connection:
            connection.execute("DELETE FROM provider_history WHERE id=3")
        self.assertTrue(install_monitor_archive(self.database))

        self.assertEqual(connection.execute("SELECT COUNT(*) FROM provider_history").fetchone(), (0,))
        self.assertCountEqual(self.archived(connection), (*BASELINE, refreshed, updated, later))
        self.assertEqual(connection.execute("PRAGMA quick_check").fetchall(), [("ok",)])

    def test_aborted_device_transaction_does_not_write_archive_samples(self):
        connection = self.initialize_history()
        self.assertTrue(install_monitor_archive(self.database))

        transient = (3, "codex", 1_790_010_800, None, None, None)
        connection.execute(INSERT_SAMPLE, transient)
        connection.execute("DELETE FROM provider_history WHERE id=3")
        connection.rollback()

        self.assertCountEqual(self.archived(connection), BASELINE)
        self.assertCountEqual(connection.execute(f"SELECT {SOURCE_COLUMNS} FROM provider_history").fetchall(), BASELINE)

    def test_incompatible_archive_table_is_left_alone(self):
        connection = self.initialize_history()
        with connection:
            connection.execute("CREATE TABLE provider_history_archive(note TEXT)")
            connection.execute("INSERT INTO provider_history_archive VALUES ('existing note')")
        old_schema = connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()

        with self.assertRaises(ValueError):
            install_monitor_archive(self.database)

        self.assertEqual(connection.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall(), old_schema)
        self.assertEqual(connection.execute("SELECT note FROM provider_history_archive").fetchall(), [("existing note",)])
        self.assertCountEqual(connection.execute(f"SELECT {SOURCE_COLUMNS} FROM provider_history").fetchall(), BASELINE)
