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


def test_home_shows_no_clients_message(http):
    response = http.get("/")

    assert response.status_code == 200
    assert "No clients yet" in response.text
    assert "Milestones" not in response.text
    assert "arrive in the next milestones" not in response.text


def test_home_offers_upload_for_clients_with_active_accounts(http):
    add_client(http)
    add_account(http)

    response = http.get("/")

    assert 'role="button" href="/clients/1/statements"' in response.text
    assert "Upload statements</a>" in response.text


def test_home_asks_for_an_account_when_client_has_none(http):
    add_client(http)

    response = http.get("/")

    assert "Add an active account to upload statements" in response.text
    assert 'href="/clients/1#accounts"' in response.text
    assert 'role="button"' not in response.text


def test_archived_accounts_do_not_enable_upload(http):
    add_client(http)
    add_account(http)
    http.post("/clients/1/accounts/1/archive", follow_redirects=False)

    response = http.get("/")

    assert "Add an active account to upload statements" in response.text
    assert 'role="button"' not in response.text


def test_statements_page_disables_upload_without_accounts(http):
    add_client(http)

    response = http.get("/clients/1/statements")

    assert response.status_code == 200
    assert "This client has no active account yet" in response.text
    assert "disabled" in upload_button(response.text)
    assert "Upload statements and cheques" in response.text


def test_statements_page_enables_upload_with_an_account(http):
    add_client(http)
    add_account(http)

    response = http.get("/clients/1/statements")

    assert "no active account" not in response.text
    assert "disabled" not in upload_button(response.text)


def test_client_menu_marks_current_section(http):
    add_client(http)

    statements = http.get("/clients/1/statements").text
    vendors = http.get("/clients/1/vendors").text
    overview = http.get("/clients/1").text

    assert re.search(r'href="/clients/1/statements"\s+aria-current="page"', statements)
    assert re.search(r'href="/clients/1/vendors"\s+aria-current="page"', vendors)
    assert re.search(r'href="/clients/1"\s+aria-current="page"', overview)


def test_client_menu_appears_on_each_client_page(http):
    add_client(http)

    for path in ["/clients/1", "/clients/1/vendors", "/clients/1/statements"]:
        text = http.get(path).text
        assert 'aria-label="Client sections"' in text
        assert 'href="/clients/1#accounts"' in text
