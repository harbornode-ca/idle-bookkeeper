import re

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config


@pytest.fixture
def http(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False)) as test_client:
        yield test_client


def add_client(http, name="Acme Ltd"):
    http.post("/clients", data={"name": name, "date_input_format": "auto"})


def add_account(http, client_id=1, name="Chequing"):
    http.post(
        f"/clients/{client_id}/accounts",
        data={"name": name, "account_type": "Bank", "currency": "CAD", "last4": "1234"},
    )


def upload_button(html):
    match = re.search(r"<button type=\"submit\"([^>]*)>Upload statements</button>", html)
    assert match is not None
    return match.group(1)


def test_main_page_lists_clients(http):
    add_client(http)

    response = http.get("/")

    assert response.status_code == 200
    assert "Acme Ltd" in response.text
    assert "No clients yet" not in response.text


def test_main_page_lists_configured_accounts(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    response = http.get("/")

    assert "TD Chequing" in response.text
    assert "****1234" in response.text


def test_show_archived_renders_archived_clients(http):
    add_client(http)
    add_account(http, name="TD Chequing")
    http.post("/clients/1/archive", follow_redirects=False)

    response = http.get("/?show_archived=1")

    assert response.status_code == 200
    assert "Acme Ltd" in response.text
    assert "TD Chequing" in response.text
    assert ">Archived<" in response.text


def test_show_archived_renders_client_with_archived_account(http):
    add_client(http)
    add_account(http, name="TD Chequing")
    http.post("/clients/1/accounts/1/archive", follow_redirects=False)
    http.post("/clients/1/archive", follow_redirects=False)

    response = http.get("/?show_archived=1")

    assert response.status_code == 200


def test_main_page_shows_empty_state(http):
    response = http.get("/")

    assert "No clients yet" in response.text
    assert "arrive in the next milestones" not in response.text


def test_main_page_offers_upload_for_clients_with_active_accounts(http):
    add_client(http)
    add_account(http)

    response = http.get("/")

    assert 'role="button" href="/clients/1#upload"' in response.text


def test_main_page_asks_for_an_account_when_client_has_none(http):
    add_client(http)

    response = http.get("/")

    assert "Add a bank or credit account first" in response.text
    assert 'href="/clients/1/accounts"' in response.text
    assert 'role="button"' not in response.text


def test_archived_accounts_do_not_enable_upload(http):
    add_client(http)
    add_account(http)
    http.post("/clients/1/accounts/1/archive", follow_redirects=False)

    response = http.get("/")

    assert "Add a bank or credit account first" in response.text
    assert 'role="button"' not in response.text


def test_overview_disables_upload_without_accounts(http):
    add_client(http)

    response = http.get("/clients/1")

    assert response.status_code == 200
    assert "no active bank or credit account" in response.text
    assert "disabled" in upload_button(response.text)
    assert "Upload statements and cheques" in response.text


def test_overview_enables_upload_with_an_account(http):
    add_client(http)
    add_account(http)

    response = http.get("/clients/1")

    assert "no active bank or credit account" not in response.text
    assert "disabled" not in upload_button(response.text)


def test_overview_shows_summary_cards(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1").text

    assert "Bank / Credit accounts" in text
    assert "TD Chequing" in text
    assert "Expense accounts" in text
    assert "Vendors" in text
    assert "Statements" in text
    assert 'href="/clients/1/accounts"' in text
    assert 'href="/clients/1/expense-accounts"' in text
    assert 'href="/clients/1/vendors"' in text
    assert 'href="/clients/1/statements"' in text


def test_client_pages_have_no_section_menu(http):
    add_client(http)

    for path in ["/clients/1", "/clients/1/accounts", "/clients/1/expense-accounts",
                 "/clients/1/vendors", "/clients/1/statements"]:
        assert 'aria-label="Client sections"' not in http.get(path).text


def test_accounts_page_lists_only_bank_and_credit_accounts(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1/accounts").text

    assert "TD Chequing" in text
    assert "Advertising" not in text


def test_expense_accounts_page_lists_only_expense_accounts(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1/expense-accounts").text

    assert "Advertising" in text
    assert "TD Chequing" not in text


def test_breadcrumb_returns_to_main_page(http):
    add_client(http)

    assert 'href="/"' in http.get("/clients/1/accounts").text
