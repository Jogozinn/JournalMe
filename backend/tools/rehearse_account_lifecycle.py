"""Rehearse 0018 on a new SQLite backup; never upgrade the source database."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from app.config import Settings
from app.migrations import upgrade_database


def snapshot(db: sqlite3.Connection, columns=None):
    if columns is None:
        tables = [
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name <> 'alembic_version'"
            )
        ]
        columns = {
            name: [row[1] for row in db.execute(f'PRAGMA table_info("{name}")')] for name in tables
        }
    result = {}
    for table, names in columns.items():
        quoted = ",".join('"' + name.replace('"', '""') + '"' for name in names)
        rows = sorted(repr(tuple(row)) for row in db.execute(f'SELECT {quoted} FROM "{table}"'))
        result[table] = {
            "rows": len(rows),
            "sha256": hashlib.sha256("\n".join(rows).encode()).hexdigest(),
        }
    return columns, result


def rehearse(source: Path, destination: Path):
    source, destination = source.resolve(strict=True), destination.resolve()
    if source == destination or destination.exists():
        raise ValueError("Destination must be a new isolated database path.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as original:
        revision = original.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        if revision != "0017":
            raise ValueError(
                f"Expected reviewed parent 0017, found {revision}; no upgrade performed."
            )
        with sqlite3.connect(destination) as copy:
            original.backup(copy)
    with sqlite3.connect(destination) as copy:
        columns, before = snapshot(copy)
        integrity_before = copy.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys_before = set(copy.execute("PRAGMA foreign_key_check").fetchall())
    settings = Settings(
        database_url="sqlite:///" + destination.as_posix(),
        data_provider="local",
        storage_provider="local",
        auto_migrate=False,
        bootstrap_local_data=False,
    )
    upgrade_database("0018", settings)
    with sqlite3.connect(destination) as copy:
        _, after = snapshot(copy, columns)
        final = copy.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        integrity_after = copy.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_keys_after = set(copy.execute("PRAGMA foreign_key_check").fetchall())
    if (
        before != after
        or final != "0018"
        or integrity_before != "ok"
        or integrity_after != "ok"
        or foreign_keys_after != foreign_keys_before
    ):
        raise RuntimeError("Rehearsal failed: inspect isolated copy; source was not modified.")
    report = {
        "source": str(source),
        "copy": str(destination),
        "from": revision,
        "to": final,
        "existing_tables_unchanged": True,
        "integrity": integrity_after,
        "existing_foreign_key_violations": len(foreign_keys_before),
        "new_foreign_key_violations": 0,
        "tables": after,
    }
    destination.with_suffix(".report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--copy", required=True, type=Path)
    args = parser.parse_args()
    result = rehearse(args.source, args.copy)
    print(json.dumps({key: value for key, value in result.items() if key != "tables"}, indent=2))
