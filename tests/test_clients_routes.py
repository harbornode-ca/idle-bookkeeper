from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config


@pytest.fixture
def client(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config)) as test_client:
        yield test_client


def create_client(http, name="Acme Ltd", fmt="auto"):
    return http.post(
        "/clients",
        data={"name": name, "date_input_format": fmt},
        follow_redirects=False,
    )


def test_clients_page_shows_empty_state(client):
    response = client.get("/clients")

    assert response.status_code == 200
    assert "No clients yet" in response.text


def test_create_client_redirects_to_detail_with_seeded_accounts(client):
    response = create_client(client)

    assert response.status_code == 303
    assert response.headers["location"] == "/clients/1"

    detail = client.get("/clients/1")
    assert detail.status_code == 200
    assert "Acme Ltd" in detail.text

    expense = client.get("/clients/1/expense-accounts")
    assert "Advertising" in expense.text
    assert "8521" in expense.text
    assert "Fuel costs (except motor vehicles)" in expense.text


def test_create_client_with_blank_name_shows_error(client):
    response = create_client(client, name="  ")

    assert response.status_code == 400
    assert "Client name is required." in response.text


def test_account_statement_date_format_is_set_per_account(client):
    create_client(client)
    client.post(
        "/clients/1/accounts",
        data={
            "name": "Visa",
            "account_type": "Credit",
            "currency": "CAD",
            "last4": "8127",
            "date_input_format": "DD/MM",
        },
        follow_redirects=False,
    )

    text = client.get("/clients/1/accounts").text

    assert '<option value="DD/MM" selected>' in text


def test_rename_client(client):
    create_client(client)

    response = client.post(
        "/clients/1/rename",
        data={"name": "Acme Corp"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "Acme Corp" in client.get("/clients/1").text


def test_rename_conflict_reopens_rename_dialog(client):
    create_client(client, name="Acme Ltd")
    create_client(client, name="Other Co")

    response = client.post("/clients/2/rename", data={"name": "acme ltd"}, follow_redirects=False)

    assert response.status_code == 400
    assert '<dialog id="rename-client" open>' in response.text
    assert "already exists" in response.text


def test_overview_has_rename_link_and_no_settings_section(client):
    create_client(client)

    text = client.get("/clients/1").text

    assert 'data-open-dialog="rename-client"' in text
    assert 'id="settings"' not in text
    assert "Statement dates" not in text


def test_add_account_and_show_it(client):
    create_client(client)

    response = client.post(
        "/clients/1/accounts",
        data={"name": "TD Chequing", "account_type": "Bank", "currency": "cad", "last4": "4321"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/clients/1/accounts"
    detail = client.get("/clients/1/accounts").text
    assert "TD Chequing" in detail
    assert "4321" in detail


def test_invalid_account_shows_error_on_detail_page(client):
    create_client(client)

    response = client.post(
        "/clients/1/accounts",
        data={"name": "Bad", "account_type": "Bank", "currency": "CAD", "last4": "12"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Last 4 digits must be exactly four digits." in response.text


def test_archive_client_hides_it_until_requested(client):
    create_client(client)

    response = client.post("/clients/1/archive", follow_redirects=False)

    assert response.status_code == 303
    assert "No clients yet" in client.get("/clients").text
    assert "Acme Ltd" in client.get("/clients?show_archived=1").text


def test_archive_and_restore_expense_account(client):
    create_client(client)

    client.post("/clients/1/expense-accounts/1/archive", data={"show_archived": "1"}, follow_redirects=False)
    assert "Archived" in client.get("/clients/1/expense-accounts?show_archived=1").text
    assert "Advertising" not in client.get("/clients/1/expense-accounts").text

    client.post("/clients/1/expense-accounts/1/restore", data={"show_archived": "1"}, follow_redirects=False)
    assert "Archived" not in client.get("/clients/1/expense-accounts").text


def test_missing_client_renders_not_found_page(client):
    response = client.get("/clients/999")

    assert response.status_code == 404
    assert "Client not found." in response.text


def test_missing_client_action_is_not_found(client):
    response = client.post(
        "/clients/999/accounts",
        data={"name": "X", "account_type": "Bank", "currency": "CAD", "last4": "1234"},
        follow_redirects=False,
    )

    assert response.status_code == 404


QB_FIXTURE = Path(__file__).parent / "fixtures" / "qb_lists.iif"


def import_qb_lists(client):
    return client.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb_lists.iif", QB_FIXTURE.read_bytes(), "application/octet-stream")},
        follow_redirects=False,
    )


def test_expense_page_flags_accounts_without_quickbooks_link(client):
    create_client(client)

    text = client.get("/clients/1/expense-accounts").text

    assert "<th>QuickBooks account</th>" in text
    assert '<span class="qb-unlinked">Not linked</span>' in text
    assert "Import a QuickBooks file" in text


def test_expense_edit_dialog_sets_and_clears_quickbooks_account(client):
    create_client(client)
    import_qb_lists(client)

    assert 'value="Office Supplies New"' in client.get("/clients/1/expense-accounts").text

    response = client.post(
        "/clients/1/expense-accounts/1",
        data={"name": "Advertising", "qb_name": "Office Supplies New"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "<td>Office Supplies New</td>" in client.get("/clients/1/expense-accounts").text

    client.post(
        "/clients/1/expense-accounts/1",
        data={"name": "Advertising", "qb_name": ""},
        follow_redirects=False,
    )
    assert "<td>Office Supplies New</td>" not in client.get("/clients/1/expense-accounts").text


def test_expense_edit_rejects_unimported_quickbooks_account(client):
    create_client(client)
    import_qb_lists(client)

    response = client.post(
        "/clients/1/expense-accounts/1",
        data={"name": "Renamed", "qb_name": "Made Up Account"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert '<dialog id="edit-expense-1" open>' in response.text
    assert "imported lists" in response.text
    assert "Advertising" in client.get("/clients/1/expense-accounts").text



def test_accounts_vendors_and_customers_show_quickbooks_flags(client):
    create_client(client)
    client.post("/clients/1/accounts", data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234"})
    client.post("/clients/1/vendors", data={"name": "Amazon", "default_expense_account_id": ""})
    client.post("/clients/1/customers", data={"name": "Acme Customer"})

    assert '<span class="qb-unlinked">Not linked</span>' in client.get("/clients/1/accounts").text
    assert "QuickBooks vendor</th>" in client.get("/clients/1/vendors").text
    assert "QuickBooks customer</th>" in client.get("/clients/1/customers").text
    assert '<span class="qb-unlinked">Not linked</span>' in client.get("/clients/1/vendors").text
    assert '<span class="qb-unlinked">Not linked</span>' in client.get("/clients/1/customers").text


def test_account_vendor_and_customer_edit_sets_quickbooks_link(client):
    create_client(client)
    client.post("/clients/1/accounts", data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234"})
    client.post("/clients/1/vendors", data={"name": "Amazon", "default_expense_account_id": ""})
    client.post("/clients/1/customers", data={"name": "Acme Customer"})
    import_qb_lists(client)

    assert 'value="Chequing"' in client.get("/clients/1/accounts").text
    assert 'value="Amazon"' in client.get("/clients/1/vendors").text
    assert 'value="Acme Customer"' in client.get("/clients/1/customers").text

    client.post(
        "/clients/1/accounts/1",
        data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234", "qb_name": "Chequing"},
        follow_redirects=False,
    )
    client.post(
        "/clients/1/vendors/1",
        data={"name": "Amazon", "default_expense_account_id": "", "qb_name": "Amazon"},
        follow_redirects=False,
    )
    client.post(
        "/clients/1/customers/1",
        data={"name": "Acme Customer", "qb_name": "Acme Customer"},
        follow_redirects=False,
    )

    accounts = client.get("/clients/1/accounts").text
    assert "<strong>QuickBooks:</strong> Chequing" in accounts
    assert "<td>Amazon</td>" in client.get("/clients/1/vendors").text
    assert "<td>Acme Customer</td>" in client.get("/clients/1/customers").text


def test_vendor_edit_rejects_quickbooks_name_not_imported(client):
    create_client(client)
    client.post("/clients/1/vendors", data={"name": "Amazon", "default_expense_account_id": ""})
    import_qb_lists(client)

    response = client.post(
        "/clients/1/vendors/1",
        data={"name": "Amazon", "default_expense_account_id": "", "qb_name": "Made Up Vendor"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "imported lists" in response.text


def test_quickbooks_dropdown_notes_names_shared_with_other_records(client):
    create_client(client)
    client.post("/clients/1/accounts", data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234"})
    client.post("/clients/1/accounts", data={"name": "Visa", "account_type": "Credit", "currency": "CAD", "last4": "5555"})
    import_qb_lists(client)

    client.post(
        "/clients/1/accounts/1",
        data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234", "qb_name": "Chequing"},
        follow_redirects=False,
    )
    # The other account's dropdown flags the shared name, and sharing is allowed.
    assert "Chequing (also used by TD Chequing)" in client.get("/clients/1/accounts").text

    response = client.post(
        "/clients/1/accounts/2",
        data={"name": "Visa", "account_type": "Credit", "currency": "CAD", "last4": "5555", "qb_name": "Chequing"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert client.get("/clients/1/accounts").text.count("<strong>QuickBooks:</strong> Chequing") == 2


def test_account_payment_method_set_from_imported_methods(client):
    create_client(client)
    client.post("/clients/1/accounts", data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234"})
    import_qb_lists(client)

    response = client.post(
        "/clients/1/accounts/1",
        data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234", "qb_name": "", "qb_payment_method": "Interac Debit"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "<strong>QB Pay Method:</strong> Interac Debit" in client.get("/clients/1/accounts").text

    response = client.post(
        "/clients/1/accounts/1",
        data={"name": "TD Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234", "qb_name": "", "qb_payment_method": "Made Up"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "imported lists" in response.text
