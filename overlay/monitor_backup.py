"""Archive original Monitor quota samples in the same SQLite transaction."""

import sqlite3
import stat
from contextlib import closing
from pathlib import Path


HISTORY = "provider_history"
ARCHIVE = "provider_history_archive"


def quote_identifier(name):
    return '"' + name.replace('"', '""') + '"'


def read_columns(connection):
    definition = connection.execute(
        "SELECT type FROM sqlite_schema WHERE name = ? COLLATE NOCASE", (HISTORY,)
    ).fetchone()
    if definition is None:
        return None
    if definition[0] != "table":
        raise ValueError(f"Monitor history is not a SQLite table: {HISTORY}")

    source = connection.execute(f"PRAGMA table_xinfo({quote_identifier(HISTORY)})").fetchall()
    names = {row[1].lower() for row in source}
    keys = [(row[1], row[2].upper()) for row in source if row[5]]
    if (
        keys != [("id", "INTEGER")]
        or "fetched_at" not in names
        or names.intersection({"archive_id", "archived_at_utc"})
        or any(row[6] for row in source)
    ):
        raise ValueError(f"Unsupported Monitor history schema: {HISTORY}")
    return [row[1] for row in source]


def archive_statement(columns, row, source_clause=""):
    fields = ", ".join(columns)
    values = ", ".join(f"{row}.{column}" for column in columns)
    # IS treats two NULLs as equal. Unary plus keeps the source affinity out of
    # the comparison so SQLite can use the archive index. typeof preserves types.
    matches = "\n       AND ".join(
        f"saved.{column} COLLATE BINARY IS +{row}.{column}"
        f" AND typeof(saved.{column}) = typeof({row}.{column})"
        for column in columns
    )
    return (
        f"INSERT INTO {ARCHIVE} ({fields})\n"
        f"SELECT {values}{source_clause}\n"
        f"WHERE NOT EXISTS (SELECT 1 FROM {ARCHIVE} AS saved\n"
        f"       WHERE {matches})"
    )


def ensure_object(connection, name, kind, statement):
    saved = connection.execute(
        "SELECT name, type, sql FROM sqlite_schema WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone()
    if saved is None:
        connection.execute(statement)
    elif saved != (name, kind, statement):
        raise ValueError(f"Incompatible Monitor archive {kind}: {name}")


def prepare_archive(connection, columns):
    # No affinities on the raw columns, so archived values keep SQLite's original
    # storage types. No foreign keys to live rows that the Monitor can remove.
    raw_columns = ",\n    ".join(columns)
    ensure_object(
        connection, ARCHIVE, "table",
        f"CREATE TABLE {ARCHIVE} (\n"
        "    archive_id INTEGER PRIMARY KEY,\n"
        "    archived_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),\n"
        f"    {raw_columns}\n"
        ")",
    )
    index = f"{ARCHIVE}_lookup"
    ensure_object(
        connection, index, "index", f"CREATE INDEX {index} ON {ARCHIVE} (id, fetched_at)"
    )
    record = archive_statement(columns, "OLD")
    for operation in ("UPDATE", "DELETE"):
        trigger = f"{HISTORY}_archive_before_{operation.lower()}"
        ensure_object(
            connection, trigger, "trigger",
            f"CREATE TRIGGER {trigger} BEFORE {operation} ON {HISTORY}\n"
            f"BEGIN\n{record};\nEND",
        )


def install_monitor_archive(database: Path) -> bool:
    """Save existing samples and protect future changes and removals atomically.

    Return False when the database or source table does not yet exist. A new
    sample stays in the live table until a subsequent launch, update, or delete.
    """
    try:
        info = database.stat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Monitor database is not a regular file: {database}")

    uri = database.resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection, connection:
        if read_columns(connection) is None:
            return False
        connection.execute("BEGIN IMMEDIATE")
        source_names = read_columns(connection)
        if source_names is None:
            return False
        source = [quote_identifier(name) for name in source_names]
        prepare_archive(connection, source)
        connection.execute(archive_statement(source, "live", f"\nFROM {HISTORY} AS live"))
    return True
