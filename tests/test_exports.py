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
            "hst_gst_tax_id, pst_tax_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                period_id, statement_id, txn.get("date", "2025-09-05"), txn["description"],
                txn.get("direction", "debit"), txn.get("amount", 1000),
                txn.get("vendor_id"), txn.get("expense_id"), txn.get("excluded", 0),
                txn.get("cheque_no", ""), txn.get("reference", ""),
                txn.get("payee", ""), txn.get("memo", ""),
                txn.get("hst_tax_id"), txn.get("pst_tax_id"),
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
        {"description": "PAYROLL", "direction": "credit", "amount": 500000, "excluded": 1},
        {"description": "REFUND IN", "direction": "credit", "amount": 500, "excluded": 0},
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[0] == [
        "Date", "Vendor", "Exp Acc", "Acc Type", "Amount",
        "Subtotal", "HST/GST", "PST", "Currency", "Notes",
    ]
    assert rows[1] == [
        "2025-09-05", "Amazon", "Office expenses", "Bank", "25.99",
        "25.99", "0.00", "0.00", "CAD", "",
    ]
    assert rows[2][3:5] == ["Bank", "-5.00"]
    assert rows[2][5:8] == ["-5.00", "0.00", "0.00"]
    assert record.row_count == 2
    assert record.excluded_count == 1
    assert record.filename.startswith("sep-statement-export-")
    assert statements_service.get_statement(conn, client_id, statement_id).status == "exported"


def test_credit_export_multiplies_by_minus_one(conn, upload_dir, setup):
    client_id, vendor, office = setup
    statement_id = add_statement(conn, client_id, "Credit", [
        {"description": "WALMART PURCHASE", "amount": 10364},
        {"description": "AMAZON RETURN", "direction": "credit", "amount": 2599,
         "vendor_id": vendor, "expense_id": office},
        {"description": "PYMT MONEY ACCOUNT", "direction": "credit", "amount": 35000, "excluded": 1},
    ])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][4] == "-103.64"
    assert rows[2][4] == "25.99"
    assert all(row[3] == "Credit" for row in rows[1:])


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
    assert rows[1][8] == "USD"
    assert rows[1][9] == "Cheque 0019; INV 1062; 8.71 USA 1.450057405"


def test_unmatched_rows_export_with_blanks(conn, upload_dir, setup):
    client_id, _, _ = setup
    statement_id = add_statement(conn, client_id, "Bank", [{"description": "UNKNOWN SHOP"}])

    record = exports_service.create_export(conn, upload_dir, client_id, statement_id, "YYYY-MM-DD")

    rows = read_csv(exports_service.export_path(upload_dir, record))
    assert rows[1][1:3] == ["", ""]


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
    assert exports_service.export_amount_cents("Bank", "debit", 100) == 100
    assert exports_service.export_amount_cents("Bank", "credit", 100) == -100
    assert exports_service.export_amount_cents("Credit", "debit", 100) == -100
    assert exports_service.export_amount_cents("Credit", "credit", 100) == 100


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
    assert rows[1][4:9] == ["120.00", "100.00", "13.00", "7.00", "CAD"]
    assert rows[2][4:8] == ["-113.00", "-100.00", "-13.00", "0.00"]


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
    assert rows[1][4] == "12.34"

    review = http.get("/clients/1/statements/1/review").text
    assert "Export history" in review
    assert "sep-statement-export-1.csv" in review

    download = http.get("/clients/1/statements/exports/1/download")
    assert download.status_code == 200
    assert download.text == response.text


def test_download_missing_export_is_not_found(http):
    assert http.get("/clients/1/statements/exports/999/download").status_code == 404
