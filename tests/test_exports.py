import csv
import io
import uuid

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config
from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import exports as exports_service
from ibk.services.quickbooks import quickbooks as qb_service
from ibk.services import statements as statements_service
from ibk.services import taxes as taxes_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import NotFoundError, ValidationError


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def upload_dir(tmp_path):
    path = tmp_path / "uploads"
    path.mkdir()
    return path


@pytest.fixture
def setup(conn):
    client_id = clients_service.create_client(conn, "Acme Ltd")
    office = next(
        e.id
        for e in clients_service.list_expense_accounts(conn, client_id)
        if e.name == "Office expenses"
    )
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    return client_id, vendor, office


def add_statement(conn, client_id, account_type, txns, currency="CAD"):
    account_id = clients_service.create_account(
        conn, client_id, f"{account_type} acct", account_type, currency, "7888"
    )
    token = uuid.uuid4().hex
    cursor = conn.execute(
        "INSERT INTO statements (client_id, account_id, original_filename, stored_path, "
        "content_type, size_bytes, sha256, status) VALUES (?, ?, 'sep statement.pdf', ?, "
        "'application/pdf', 10, ?, 'extracted')",
        (client_id, account_id, f"{token}.pdf", token),
    )
    statement_id = cursor.lastrowid
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
        "VALUES (?, 1, '2025-09-01', '2025-09-30', 'vision')",
        (statement_id,),
    )
    period_id = cursor.lastrowid
    for txn in txns:
        conn.execute(
            "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
            "amount_cents, vendor_id, expense_account_id, excluded, cheque_no, reference, payee, memo, "
            "hst_gst_tax_id, pst_tax_id, txn_type, customer_id, payment_method_id, "
            "deposit_type_id, from_account_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                period_id, statement_id, txn.get("date", "2025-09-05"), txn["description"],
                txn.get("direction", "debit"), txn.get("amount", 1000),
                txn.get("vendor_id"), txn.get("expense_id"), txn.get("excluded", 0),
                txn.get("cheque_no", ""), txn.get("reference", ""),
                txn.get("payee", ""), txn.get("memo", ""),
                txn.get("hst_tax_id"), txn.get("pst_tax_id"),
                txn.get("txn_type", "expense"), txn.get("customer_id"),
                txn.get("payment_method_id"), txn.get("deposit_type_id"),
                txn.get("from_account_id"),
            ),
        )
    conn.commit()
    return statement_id


def read_csv(path):
    with path.open(newline="") as handle:
        return list(csv.reader(handle))


def test_bank_export_signs_and_columns(conn, upload_dir, setup):
    client_id, vendor, office = setup
    statement_id = add_statement(conn, client_id, "Bank", [
        {"description": "AMZN MKTP", "amount": 2599, "vendor_id": vendor, "expense_id": office},
        {"description": "PAYROLL", "direction": "credit", "amount": 500000, "txn_type": "deposit"},
        {"description": "REFUND IN", "direction": "credit", "amount": 500},
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[0] == exports_service.COLUMNS
    assert rows[1] == [
        "2025-09-05", "Expense", "Amazon", "Office expenses", "", "", "", "",
        "Bank", "-25.99", "-25.99", "0.00", "0.00", "CAD", "",
    ]
    assert rows[2][1] == "Deposit" and rows[2][8:11] == ["Bank", "5000.00", "5000.00"]
    assert rows[3][1] == "Expense" and rows[3][9:12] == ["5.00", "5.00", "0.00"]
    assert record.row_count == 3
    assert record.excluded_count == 0
    assert record.filename.startswith("sep-statement-export-")
    assert statements_service.get_statement(conn, client_id, statement_id).status == "exported"


def test_credit_export_signs(conn, upload_dir, setup):
    client_id, vendor, office = setup
    statement_id = add_statement(conn, client_id, "Credit", [
        {"description": "WALMART PURCHASE", "amount": 10364},
        {"description": "AMAZON RETURN", "direction": "credit", "amount": 2599,
         "vendor_id": vendor, "expense_id": office},
        {"description": "PYMT MONEY ACCOUNT", "direction": "credit", "amount": 35000,
         "txn_type": "payment"},
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][9] == "103.64"
    assert rows[2][9] == "-25.99"
    assert rows[3][1] == "Payment" and rows[3][9] == "-350.00"
    assert all(row[8] == "Credit" for row in rows[1:])


def test_date_format_and_notes_and_currency(conn, upload_dir, setup):
    client_id, vendor, office = setup
    statement_id = add_statement(conn, client_id, "Bank", [
        {
            "description": "E.M.E Engineering Inc", "amount": 397760, "vendor_id": vendor,
            "expense_id": office, "cheque_no": "0019", "memo": "INV 1062",
            "reference": "8.71 USA 1.450057405", "payee": "E.M.E Engineering Inc",
            "date": "2025-03-24",
        },
    ], currency="USD")

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "DD-MM-YYYY")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][0] == "24-03-2025"
    assert rows[1][13] == "USD"
    assert rows[1][14] == "Cheque 0019; INV 1062; 8.71 USA 1.450057405"


def test_unmatched_rows_export_with_blanks(conn, upload_dir, setup):
    client_id, _, _ = setup
    statement_id = add_statement(conn, client_id, "Bank", [{"description": "UNKNOWN SHOP"}])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][2:4] == ["", ""]


def test_export_without_transactions_is_rejected(conn, upload_dir, setup):
    client_id, _, _ = setup
    statement_id = add_statement(conn, client_id, "Bank", [])

    with pytest.raises(ValidationError, match="no transactions"):
        exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")


def test_export_wrong_client_is_not_found(conn, upload_dir, setup):
    client_id, _, _ = setup
    other = clients_service.create_client(conn, "Other Co")
    statement_id = add_statement(conn, client_id, "Bank", [{"description": "X"}])

    with pytest.raises(NotFoundError):
        exports_service.create_export(conn, upload_dir, other, statement_id, "YYYY-MM-DD")


def test_second_export_adds_history(conn, upload_dir, setup):
    client_id, _, _ = setup
    statement_id = add_statement(conn, client_id, "Bank", [{"description": "SHOP"}])

    first = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")
    second = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    history = exports_service.list_exports(conn, client_id, statement_id)
    assert [r.id for r in history] == [second.id, first.id]
    assert exports_service.get_export(conn, client_id, first.id).filename == first.filename


def test_signs_directly():
    assert exports_service.export_amount_cents("Bank", "debit", 100) == -100
    assert exports_service.export_amount_cents("Bank", "credit", 100) == 100
    assert exports_service.export_amount_cents("Credit", "debit", 100) == 100
    assert exports_service.export_amount_cents("Credit", "credit", 100) == -100


def test_split_tax_amounts_directly():
    split = exports_service.split_tax_amounts
    assert split(12000, 130000, 70000) == (10000, 1300, 700)
    assert split(10000, 130000, 70000) == (8333, 1084, 583)
    assert split(11300, 130000, None) == (10000, 1300, 0)
    assert split(10700, None, 70000) == (10000, 0, 700)
    assert split(2599, None, None) == (2599, 0, 0)
    assert split(-10364, 130000, None) == (-9172, -1192, 0)
    for amount, hst, pst in [
        (9999, 130000, 99750), (1, 50000, 70000), (123456, 140000, 0),
    ]:
        parts = split(amount, hst, pst)
        assert sum(parts) == amount


def test_export_includes_tax_split(conn, upload_dir, setup):
    client_id, vendor, office = setup
    hst_id = taxes_service.create_tax(conn, client_id, "hst_gst", "HST 13%", "13")
    pst_id = taxes_service.create_tax(conn, client_id, "pst", "PST 7%", "7")
    statement_id = add_statement(conn, client_id, "Bank", [
        {
            "description": "SHOP WITH TAX", "amount": 12000,
            "hst_tax_id": hst_id, "pst_tax_id": pst_id,
        },
        {
            "description": "TAXED REFUND", "direction": "credit", "amount": 11300,
            "hst_tax_id": hst_id,
        },
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][9:14] == ["-120.00", "-100.00", "-13.00", "-7.00", "CAD"]
    assert rows[2][9:13] == ["113.00", "100.00", "13.00", "0.00"]


def test_export_all_types_wide_columns(conn, upload_dir, setup):
    from ibk.services import customers as customers_service
    from ibk.services import transaction_lists as lists_service

    client_id, vendor, office = setup
    customer_id = customers_service.create_customer(conn, client_id, "Acme Customer")
    method_id = next(
        item.id
        for item in lists_service.list_items(conn, client_id, "payment_method")
        if item.name == "E-Transfer"
    )
    deposit_id = next(
        item.id
        for item in lists_service.list_items(conn, client_id, "deposit_type")
        if item.name == "Payroll"
    )
    bank_account = clients_service.create_account(
        conn, client_id, "Savings", "Bank", "CAD", "1234"
    )
    statement_id = add_statement(conn, client_id, "Credit", [
        {
            "description": "CUSTOMER PAYMENT", "direction": "credit", "amount": 50000,
            "txn_type": "receivable", "customer_id": customer_id,
            "payment_method_id": method_id,
        },
        {
            "description": "PYMT MONEY ACCOUNT", "direction": "credit", "amount": 20000,
            "txn_type": "payment", "from_account_id": bank_account,
        },
    ])
    bank_statement = add_statement(conn, client_id, "Bank", [
        {
            "description": "PAYROLL", "direction": "credit", "amount": 300000,
            "txn_type": "deposit", "deposit_type_id": deposit_id,
        },
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")
    rows = read_csv(exports_service.export_path(upload_dir, record))
    by_type = {row[1]: row for row in rows[1:]}
    assert by_type["Receivable"][4:7] == ["Acme Customer", "E-Transfer", ""]
    assert by_type["Receivable"][9] == "-500.00"
    assert by_type["Payment"][7] == "Savings (1234)"
    assert by_type["Payment"][9:13] == ["-200.00", "-200.00", "0.00", "0.00"]

    record2 = exports_service.create_export(conn, upload_dir, client_id, bank_statement, "YYYY-MM-DD")
    rows2 = read_csv(exports_service.export_path(upload_dir, record2))
    assert rows2[1][1] == "Deposit"
    assert rows2[1][6] == "Payroll"
    assert rows2[1][9] == "3000.00"


# --- routes ---


@pytest.fixture
def http(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd"})
        conn2 = connect(config.database_path)
        add_statement(conn2, 1, "Bank", [{"description": "SHOP ONE", "amount": 1234}])
        conn2.close()
        yield test_client


def test_export_route_downloads_csv_and_records_history(http):
    response = http.post("/clients/1/statements/1/export")

    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert "sep-statement-export-1.csv" in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == exports_service.COLUMNS
    assert rows[1][9] == "-12.34"

    review = http.get("/clients/1/statements/1/review").text
    assert "Export history" in review
    assert "sep-statement-export-1.csv" in review

    download = http.get("/clients/1/statements/exports/1/download")
    assert download.status_code == 200
    assert download.text == response.text


def test_download_missing_export_is_not_found(http):
    assert http.get("/clients/1/statements/exports/999/download").status_code == 404


def test_csv_export_works_without_quickbooks_links(conn, upload_dir, setup):
    client_id, vendor, office = setup
    statement_id = add_statement(conn, client_id, "Bank", [
        {"description": "AMZN MKTP", "amount": 2599, "vendor_id": vendor, "expense_id": office},
    ])
    assert qb_service.unlinked_entities(conn, client_id, statement_id)

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][2] == "Amazon" and rows[1][3] == "Office expenses"
