from pathlib import Path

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
        data={"kind": "hst_gst", "name": "Bad HST", "rate_percent": "nope"},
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
    tax_id = taxes_service.create_tax(conn, client_id, "hst_gst", "GST 5%", "5")

    tax = taxes_service.get_tax(conn, client_id, tax_id)
    assert tax.name == "GST 5%" and tax.rate_e4 == 50000 and tax.rate_percent == "5"

    with pytest.raises(ValidationError, match="already exists"):
        taxes_service.create_tax(conn, client_id, "hst_gst", "gst 5%", "6")

    taxes_service.update_tax(conn, client_id, tax_id, "GST 6%", "6")
    assert taxes_service.get_tax(conn, client_id, tax_id).rate_percent == "6"

    taxes_service.set_tax_archived(conn, client_id, tax_id, True)
    assert taxes_service.list_taxes(conn, client_id, kind="hst_gst") == []


def test_assign_transaction_rejects_unknown_tax(conn, client_id):
    account_id = clients_service.create_account(
        conn, client_id, "Main", "Bank", "CAD", "7888"
    )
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
            hst_gst_tax_id=99999,
        )


def test_receivable_keyword_section(http):
    http.post(
        "/clients/1/statement-settings/receivable-keywords",
        data={"keyword": "PAYMENT RECEIVED"},
        follow_redirects=False,
    )

    text = http.get("/clients/1/statement-settings").text
    assert "Receivable keywords" in text and "PAYMENT RECEIVED" in text


def test_payment_method_section(http):
    text = http.get("/clients/1/statement-settings").text
    # Seeded on client creation.
    assert "E-Transfer" in text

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


QB_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "qb_lists.iif"


def _payment_method_id(tmp_path, name):
    from ibk.services import transaction_lists as lists_service

    conn2 = connect(tmp_path / "db" / "ibk.db")
    try:
        return next(
            item.id
            for item in lists_service.list_items(conn2, 1, "payment_method", include_archived=True)
            if item.name == name
        )
    finally:
        conn2.close()


def test_payment_methods_show_quickbooks_mapping_flag(http):
    text = http.get("/clients/1/statement-settings").text

    assert "<th>QuickBooks payment method</th>" in text
    assert '<span class="qb-unlinked">Not linked</span>' in text


def test_payment_method_edit_maps_to_imported_quickbooks_method(http, tmp_path):
    http.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb_lists.iif", QB_FIXTURE_PATH.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    method_id = _payment_method_id(tmp_path, "Direct Deposit")
    assert 'value="Interac Debit"' in http.get("/clients/1/statement-settings").text

    response = http.post(
        f"/clients/1/statement-settings/payment-methods/{method_id}",
        data={"name": "Direct Deposit", "qb_name": "Interac Debit"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "<td>Interac Debit</td>" in http.get("/clients/1/statement-settings").text

    http.post(
        f"/clients/1/statement-settings/payment-methods/{method_id}",
        data={"name": "Direct Deposit", "qb_name": ""},
        follow_redirects=False,
    )
    assert "<td>Interac Debit</td>" not in http.get("/clients/1/statement-settings").text


def test_payment_method_edit_rejects_unimported_quickbooks_name(http, tmp_path):
    http.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb_lists.iif", QB_FIXTURE_PATH.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    method_id = _payment_method_id(tmp_path, "Direct Deposit")

    response = http.post(
        f"/clients/1/statement-settings/payment-methods/{method_id}",
        data={"name": "Renamed", "qb_name": "Made Up Method"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "imported lists" in response.text
    assert f'<dialog id="edit-payment_method-{method_id}" open>' in response.text


def test_tax_rows_show_quickbooks_purchase_item_mapping(http, tmp_path):
    http.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb_lists.iif", QB_FIXTURE_PATH.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "GST 5%", "rate_percent": "5"},
        follow_redirects=False,
    )

    text = http.get("/clients/1/statement-settings").text
    assert "<th>QuickBooks purchase item</th>" in text
    assert '<span class="qb-unlinked">Not linked</span>' in text
    assert 'value="GST On Purchase 5%"' in text

    response = http.post(
        "/clients/1/statement-settings/taxes/1",
        data={"name": "GST 5%", "rate_percent": "5", "qb_purchase_item": "GST On Purchase 5%"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "<td>GST On Purchase 5%</td>" in http.get("/clients/1/statement-settings").text


def test_tax_mapping_rejects_rate_mismatch(http, tmp_path):
    http.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb_lists.iif", QB_FIXTURE_PATH.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )
    http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "HST 13%", "rate_percent": "13"},
        follow_redirects=False,
    )

    response = http.post(
        "/clients/1/statement-settings/taxes/1",
        data={"name": "HST 13%", "rate_percent": "13", "qb_purchase_item": "GST On Purchase 5%"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "same rate" in response.text
