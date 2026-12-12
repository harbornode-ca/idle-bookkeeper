import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config
from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import matching, taxes as taxes_service
from ibk.services.clients import ValidationError
from ibk.services.taxes import format_rate, parse_rate_percent


@pytest.fixture
def http(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd"})
        yield test_client


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def client_id(conn):
    return clients_service.create_client(conn, "Acme Ltd")


def test_settings_page_lists_seeded_keywords_with_remove(http):
    text = http.get("/clients/1/statement-settings").text

    assert "Payment keywords" in text
    assert "PYMT" in text
    assert "Returns keywords" in text
    assert "REFUND" in text
    # Seeds can be removed too (per-client suppression).
    assert "/clients/1/statement-settings/payment-keywords/1/delete" in text


def test_remove_seed_keyword_via_settings_only_affects_client(http):
    http.post("/clients", data={"name": "Other Co"})

    http.post("/clients/1/statement-settings/payment-keywords/1/delete", follow_redirects=False)

    assert "PYMT" not in http.get("/clients/1/statement-settings").text
    assert "PYMT" in http.get("/clients/2/statement-settings").text


def test_return_keyword_add_and_delete_via_settings(http):
    response = http.post(
        "/clients/1/statement-settings/return-keywords",
        data={"keyword": "CREDIT VOUCHER"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "CREDIT VOUCHER" in http.get("/clients/1/statement-settings").text


def test_tax_crud_via_settings(http):
    response = http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "HST 13%", "rate_percent": "13"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    text = http.get("/clients/1/statement-settings").text
    assert "HST 13%" in text and "13%" in text

    http.post(
        "/clients/1/statement-settings/taxes/1",
        data={"kind": "hst_gst", "name": "HST 14%", "rate_percent": "14"},
        follow_redirects=False,
    )
    text = http.get("/clients/1/statement-settings").text
    assert "HST 14%" in text

    http.post("/clients/1/statement-settings/taxes/1/archive", follow_redirects=False)
    assert "HST 14%" not in http.get("/clients/1/statement-settings").text
    archived_text = http.get("/clients/1/statement-settings?show_archived=1").text
    assert "HST 14%" in archived_text and "Archived" in archived_text

    http.post(
        "/clients/1/statement-settings/taxes/1/restore",
        data={"show_archived": "1"},
        follow_redirects=False,
    )
    assert "HST 14%" in http.get("/clients/1/statement-settings").text


def test_tax_create_with_invalid_rate_shows_error(http):
    response = http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "pst", "name": "Bad PST", "rate_percent": "nope"},
    )

    assert response.status_code == 400
    assert "Rate percent must be a number" in response.text


def test_parse_and_format_rate_percent():
    assert parse_rate_percent("13") == 130000
    assert parse_rate_percent("13%") == 130000
    assert parse_rate_percent("9.975") == 99750
    assert format_rate(130000) == "13"
    assert format_rate(99750) == "9.975"
    assert format_rate(79500) == "7.95"
    with pytest.raises(ValidationError):
        parse_rate_percent("0")
    with pytest.raises(ValidationError):
        parse_rate_percent("100")
    with pytest.raises(ValidationError):
        parse_rate_percent("abc")


def test_tax_service_crud_and_duplicates(conn, client_id):
    tax_id = taxes_service.create_tax(conn, client_id, "pst", "PST 7%", "7")

    tax = taxes_service.get_tax(conn, client_id, tax_id)
    assert tax.name == "PST 7%" and tax.rate_e4 == 70000 and tax.rate_percent == "7"

    with pytest.raises(ValidationError, match="already exists"):
        taxes_service.create_tax(conn, client_id, "pst", "pst 7%", "8")

    taxes_service.update_tax(conn, client_id, tax_id, "PST 8%", "8")
    assert taxes_service.get_tax(conn, client_id, tax_id).rate_percent == "8"

    taxes_service.set_tax_archived(conn, client_id, tax_id, True)
    assert taxes_service.list_taxes(conn, client_id, kind="pst") == []


def test_assign_transaction_rejects_wrong_kind_tax(conn, client_id):
    account_id = clients_service.create_account(
        conn, client_id, "Main", "Bank", "CAD", "7888"
    )
    pst_id = taxes_service.create_tax(conn, client_id, "pst", "PST 7%", "7")
    cursor = conn.execute(
        "INSERT INTO statements (client_id, account_id, original_filename, stored_path, "
        "content_type, size_bytes, sha256, status) VALUES (?, ?, 'x.pdf', 'x.pdf', "
        "'application/pdf', 10, 'abc', 'extracted')",
        (client_id, account_id),
    )
    statement_id = cursor.lastrowid
    period_id = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
        "VALUES (?, 1, '2025-09-01', '2025-09-30', 'vision')",
        (statement_id,),
    ).lastrowid
    txn_id = conn.execute(
        "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
        "amount_cents) VALUES (?, ?, '2025-09-05', 'SHOP', 'debit', 1000)",
        (period_id, statement_id),
    ).lastrowid
    conn.commit()

    with pytest.raises(ValidationError, match="active tax"):
        matching.assign_transaction(
            conn, client_id, statement_id, txn_id, None, None,
            hst_gst_tax_id=pst_id,
        )


def test_deposit_and_receivable_keyword_sections(http):
    http.post(
        "/clients/1/statement-settings/deposit-keywords",
        data={"keyword": "PAYROLL"},
        follow_redirects=False,
    )
    http.post(
        "/clients/1/statement-settings/receivable-keywords",
        data={"keyword": "PAYMENT RECEIVED"},
        follow_redirects=False,
    )

    text = http.get("/clients/1/statement-settings").text
    assert "Deposit keywords" in text and "PAYROLL" in text
    assert "Receivable keywords" in text and "PAYMENT RECEIVED" in text


def test_deposit_type_and_payment_method_sections(http):
    text = http.get("/clients/1/statement-settings").text
    # Seeded on client creation.
    assert "Payroll" in text and "E-Transfer" in text

    response = http.post(
        "/clients/1/statement-settings/payment-methods",
        data={"name": "Wire"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    text = http.get("/clients/1/statement-settings").text
    assert "Wire" in text


def test_payment_method_keyword_via_settings(http):
    text = http.get("/clients/1/statement-settings").text
    assert "E-Transfer" in text

    # Seeded payment methods for the first client: Cash=1, Cheque=2, E-Transfer=3.
    response = http.post(
        "/clients/1/statement-settings/payment-methods/keywords/add",
        data={"item_id": "3", "keyword": "INTERAC"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "INTERAC" in http.get("/clients/1/statement-settings").text
