from ibk.db import connect, migrate


def test_migrate_creates_schema_and_records_version(tmp_path):
    connection = connect(tmp_path / "db" / "ibk.db")
    try:
        applied = migrate(connection)

        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        versions = [row["version"] for row in connection.execute("SELECT version FROM schema_version")]
    finally:
        connection.close()

    assert applied == 12
    assert "app_info" in tables
    assert {"clients", "accounts", "expense_accounts", "vendors", "vendor_aliases"} <= tables
    assert {"statements", "jobs", "statement_periods", "transactions", "extraction_pages", "payment_keywords", "embeddings", "exports"} <= tables
    assert {"return_keywords", "suppressed_keywords", "taxes"} <= tables
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]


def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "ibk.db"
    connection = connect(path)
    try:
        migrate(connection)
        applied = migrate(connection)
        count = connection.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
    finally:
        connection.close()

    assert applied == 12
    assert count == 12


def test_connect_enables_foreign_keys(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    try:
        enabled = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        connection.close()

    assert enabled == 1
