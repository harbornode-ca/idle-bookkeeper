from ibk.db import _migration_scripts, connect, migrate


def test_migrate_creates_schema_and_records_version(tmp_path):
    connection = connect(tmp_path / "db" / "ibk.db")
    try:
        applied = migrate(connection)

        tables = {
            row["name"]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        versions = [row["version"] for row in connection.execute("SELECT version FROM schema_version")]
        indexes = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'qb_links'"
            )
        }
    finally:
        connection.close()

    assert applied == 18
    assert "app_info" in tables
    assert {"clients", "accounts", "expense_accounts", "vendors", "vendor_aliases"} <= tables
    assert {"statements", "jobs", "statement_periods", "transactions", "extraction_pages", "payment_keywords", "embeddings", "exports"} <= tables
    assert {"return_keywords", "suppressed_keywords", "taxes"} <= tables
    assert {"customers", "customer_aliases", "deposit_types", "payment_methods", "deposit_type_keywords", "payment_method_keywords", "deposit_keywords", "receivable_keywords"} <= tables
    assert {"qb_links", "qb_settings", "qb_imports", "qb_exports"} <= tables
    assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18]
    assert "qb_links_qb_name_unique" not in indexes
    assert "qb_links_entity_unique" in indexes


def test_migrate_is_idempotent(tmp_path):
    path = tmp_path / "ibk.db"
    connection = connect(path)
    try:
        migrate(connection)
        applied = migrate(connection)
        count = connection.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0]
    finally:
        connection.close()

    assert applied == 18
    assert count == 18


def test_migration_13_backfills_types_and_seeds_lists(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        for version, script in _migration_scripts():
            if version <= 12:
                connection.executescript(script.read_text(encoding="utf-8"))
                connection.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (version,)
                )
        connection.execute("INSERT INTO clients (id, name) VALUES (1, 'Acme')")
        connection.execute(
            "INSERT INTO accounts (id, client_id, name, account_type, currency, last4) "
            "VALUES (1, 1, 'Chequing', 'Bank', 'CAD', '7888'), "
            "(2, 1, 'Visa', 'Credit', 'CAD', '1234')"
        )
        connection.execute(
            "INSERT INTO statements (id, client_id, account_id, original_filename, "
            "stored_path, content_type, size_bytes, sha256, status) VALUES "
            "(1, 1, 1, 'bank.pdf', 'b', 'application/pdf', 1, 'b', 'extracted'), "
            "(2, 1, 2, 'card.pdf', 'c', 'application/pdf', 1, 'c', 'extracted')"
        )
        connection.execute(
            "INSERT INTO statement_periods (id, statement_id, position, source) "
            "VALUES (1, 1, 1, 'vision'), (2, 2, 1, 'vision')"
        )
        connection.execute(
            "INSERT INTO transactions (id, period_id, statement_id, txn_date, "
            "description, direction, amount_cents, excluded, exclude_reason) VALUES "
            "(1, 1, 1, '2025-09-01', 'PAYROLL', 'credit', 100, 1, 'deposit'), "
            "(2, 2, 2, '2025-09-02', 'PYMT X', 'credit', 100, 1, 'payment_keyword'), "
            "(3, 1, 1, '2025-09-03', 'SHOP', 'debit', 100, 0, '')"
        )
        connection.commit()

        script13 = next(s for v, s in _migration_scripts() if v == 13)
        connection.executescript(script13.read_text(encoding="utf-8"))

        types = {
            row["id"]: row["txn_type"]
            for row in connection.execute("SELECT id, txn_type FROM transactions")
        }
        assert types == {1: "deposit", 2: "payment", 3: "expense"}
        assert connection.execute(
            "SELECT COUNT(*) FROM deposit_types WHERE client_id = 1"
        ).fetchone()[0] == 4
        assert connection.execute(
            "SELECT COUNT(*) FROM payment_methods WHERE client_id = 1"
        ).fetchone()[0] == 6
        assert connection.execute(
            "SELECT COUNT(*) FROM embeddings"
        ).fetchone()[0] == 0
    finally:
        connection.close()


def test_connect_enables_foreign_keys(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    try:
        enabled = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    finally:
        connection.close()

    assert enabled == 1


def test_migration_16_removes_pst_and_converts_deposits(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
        )
        for version, script in _migration_scripts():
            if version <= 15:
                connection.executescript(script.read_text(encoding="utf-8"))
                connection.execute(
                    "INSERT INTO schema_version (version) VALUES (?)", (version,)
                )
        connection.execute("INSERT INTO clients (id, name) VALUES (1, 'Acme')")
        connection.execute(
            "INSERT INTO accounts (id, client_id, name, account_type, currency, last4) "
            "VALUES (1, 1, 'Chequing', 'Bank', 'CAD', '7888')"
        )
        connection.execute(
            "INSERT INTO taxes (id, client_id, kind, name, rate_e4) VALUES (1, 1, 'pst', 'PST 7%', 70000)"
        )
        connection.execute(
            "INSERT INTO statements (id, client_id, account_id, original_filename, stored_path, "
            "content_type, size_bytes, sha256, status) VALUES (1, 1, 1, 'sep.pdf', 'sep.pdf', "
            "'application/pdf', 10, 'abc', 'extracted')"
        )
        connection.execute(
            "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
            "VALUES (1, 1, '2025-09-01', '2025-09-30', 'vision')"
        )
        connection.execute(
            "INSERT INTO transactions (id, period_id, statement_id, txn_date, description, "
            "direction, amount_cents, txn_type, pst_tax_id) "
            "VALUES (1, 1, 1, '2025-09-05', 'PAYROLL', 'credit', 5000, 'deposit', 1)"
        )
        connection.commit()

        script16 = next(s for v, s in _migration_scripts() if v == 16)
        connection.executescript(script16.read_text(encoding="utf-8"))

        row = connection.execute(
            "SELECT txn_type, pst_tax_id FROM transactions WHERE id = 1"
        ).fetchone()
        assert row["txn_type"] == "receivable" and row["pst_tax_id"] is None
    finally:
        connection.close()
