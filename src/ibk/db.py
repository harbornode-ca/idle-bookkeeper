from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def migrate(connection: sqlite3.Connection) -> int:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
    )
    current = connection.execute(
        "SELECT COALESCE(MAX(version), 0) FROM schema_version"
    ).fetchone()[0]

    applied = current
    for version, script in _migration_scripts():
        if version <= current:
            continue
        connection.executescript(script.read_text(encoding="utf-8"))
        connection.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
        connection.commit()
        applied = version
    return applied


def _migration_scripts() -> list[tuple[int, Path]]:
    scripts = []
    for script in sorted(MIGRATIONS_DIR.glob("*.sql")):
        prefix, _, _ = script.name.partition("_")
        scripts.append((int(prefix), script))
    return scripts
