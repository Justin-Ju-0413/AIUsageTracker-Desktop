"""Exercise the packaged archive against the pinned Monitor on a disposable runner."""

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path


def prepare(database, fixture, overlay):
    sys.path.insert(0, str(overlay))
    from monitor_backup import install_monitor_archive

    # Monitor retains the highest ID per provider and UTC hour in the 7–90 day window.
    hour = int(time.time()) // 3600 * 3600 - 10 * 86400
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("""
            INSERT INTO providers (provider_id, provider_name, auth_source, created_at, updated_at, is_active)
            VALUES ('codex', 'OpenAI (Codex)', 'manual', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 1)
            ON CONFLICT(provider_id) DO NOTHING
        """)
        insert = """
            INSERT INTO provider_history (
                provider_id, fetched_at, is_available, status_message, requests_used,
                requests_available, requests_percentage, details_json
            ) VALUES ('codex', ?, 1, ?, ?, 100, ?, ?)
        """
        compacted = connection.execute(insert, (hour + 60, "archive fixture original", 12.5, 12.5, "[]")).lastrowid
        retained = connection.execute(insert, (hour + 120, "archive fixture retained", 28.25, 28.25, None)).lastrowid
        original = connection.execute("SELECT * FROM provider_history").fetchall()

    if not install_monitor_archive(database):
        raise RuntimeError("Packaged archive did not find the native Monitor database")

    # This version was absent at installation and must be captured by Monitor's real DELETE.
    with closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)) as connection, connection:
        connection.execute("UPDATE provider_history SET status_message=? WHERE id=?", ("archive fixture updated", compacted))
        changed = connection.execute("SELECT * FROM provider_history WHERE id=?", (compacted,)).fetchone()
        columns = [column[1] for column in connection.execute("PRAGMA table_info(provider_history)")]
    fixture.write_text(json.dumps({"rows": [*original, changed], "columns": columns, "keep": retained, "remove": compacted}), encoding="utf-8")


def verify(database, fixture):
    expected = json.loads(fixture.read_text(encoding="utf-8"))
    removed, kept = expected["remove"], expected["keep"]
    active_ids = [removed, kept]
    columns = ", ".join('"' + name.replace('"', '""') + '"' for name in expected["columns"])
    deadline = time.monotonic() + 75
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        while True:
            rows = connection.execute("SELECT id FROM provider_history WHERE id IN (?, ?) ORDER BY id", active_ids).fetchall()
            if rows != [(removed,), (kept,)] or time.monotonic() >= deadline:
                break
            time.sleep(0.3)
        if rows != [(kept,)]:
            raise RuntimeError(f"Upstream Monitor did not compact the two seeded samples as expected, found {rows!r}")

        archived = connection.execute(f"SELECT {columns} FROM provider_history_archive").fetchall()
        if any(archived.count(tuple(row)) != 1 for row in expected["rows"]):
            raise RuntimeError("The archive did not retain one exact copy of every original row and the updated old sample")
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise RuntimeError("The Monitor database failed SQLite quick_check after compaction")
    print("Pinned Monitor removed the older sample and kept its exact original and updated values in the archive.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "verify"))
    parser.add_argument("database", type=Path)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--overlay", type=Path)
    args = parser.parse_args()
    if args.action == "prepare":
        if args.overlay is None:
            parser.error("--overlay is required for prepare")
        prepare(args.database.resolve(), args.fixture, args.overlay)
    else:
        verify(args.database.resolve(), args.fixture)
