import re

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config


@pytest.fixture
def client(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd", "date_input_format": "auto"})
        yield test_client


def rent_expense_id(http):
    html = http.get("/clients/1/expense-accounts").text
    for match in re.finditer(r'<dialog id="edit-expense-(\d+)"(.*?)</dialog>', html, re.S):
        if 'value="Rent"' in match.group(2):
            return match.group(1)
    raise AssertionError("Rent expense account not found")


def test_vendors_page_shows_empty_state(client):
    response = client.get("/clients/1/vendors")

    assert response.status_code == 200
    assert "No vendors yet" in response.text


def test_client_page_links_to_vendors(client):
    assert 'href="/clients/1/vendors"' in client.get("/clients/1").text


def test_create_vendor_redirects_to_detail(client):
    rent = rent_expense_id(client)

    response = client.post(
        "/clients/1/vendors",
        data={"name": "Landlord Co", "default_expense_account_id": rent},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/clients/1/vendors"
    listing = client.get("/clients/1/vendors").text
    assert "Landlord Co" in listing
    assert "Rent" in listing


def test_create_vendor_with_blank_name_shows_error(client):
    response = client.post(
        "/clients/1/vendors",
        data={"name": "", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Vendor name is required." in response.text


def test_create_vendor_with_non_numeric_expense_is_rejected(client):
    response = client.post(
        "/clients/1/vendors",
        data={"name": "Landlord", "default_expense_account_id": "abc"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "Choose a valid expense account." in response.text


def test_vendor_list_has_add_show_archived_and_dialogs(client):
    client.post(
        "/clients/1/vendors",
        data={"name": "Landlord Co", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    text = client.get("/clients/1/vendors").text

    assert 'data-open-dialog="add-vendor"' in text
    assert '<dialog id="add-vendor"' in text
    assert 'data-open-dialog="edit-vendor-1"' in text
    assert '<dialog id="edit-vendor-1"' in text
    assert 'href="/clients/1/vendors?show_archived=1"' in text
    assert "<th>Default expense account</th>" in text
    assert text.index(">Archive</button>") < text.index('data-open-dialog="edit-vendor-1">Edit')
    assert 'href="/clients/1/vendors/1">Landlord Co</a>' in text


def test_failed_vendor_edit_reopens_its_dialog(client):
    client.post(
        "/clients/1/vendors",
        data={"name": "Landlord", "default_expense_account_id": ""},
        follow_redirects=False,
    )
    client.post(
        "/clients/1/vendors",
        data={"name": "Hydro", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    response = client.post(
        "/clients/1/vendors/1",
        data={"name": "hydro", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert '<dialog id="edit-vendor-1" open>' in response.text
    assert "already exists" in response.text


def test_archive_toggle_keeps_show_archived_view(client):
    client.post(
        "/clients/1/vendors",
        data={"name": "Landlord", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    response = client.post(
        "/clients/1/vendors/1/archive",
        data={"show_archived": "1"},
        follow_redirects=False,
    )

    assert response.headers["location"] == "/clients/1/vendors?show_archived=1"
    assert ">Activate</button>" in client.get("/clients/1/vendors?show_archived=1").text


def test_add_and_remove_alias(client):
    client.post(
        "/clients/1/vendors",
        data={"name": "Joe's Pizza", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    added = client.post(
        "/clients/1/vendors/1/aliases",
        data={"alias": "sq *joes pizza"},
        follow_redirects=False,
    )
    assert added.status_code == 303
    assert "SQ *JOES PIZZA" in client.get("/clients/1/vendors/1").text

    removed = client.post("/clients/1/vendors/1/aliases/1/delete", follow_redirects=False)
    assert removed.status_code == 303
    assert "No aliases yet" in client.get("/clients/1/vendors/1").text


def test_duplicate_alias_shows_error(client):
    for name in ("First", "Second"):
        client.post(
            "/clients/1/vendors",
            data={"name": name, "default_expense_account_id": ""},
            follow_redirects=False,
        )
    client.post("/clients/1/vendors/1/aliases", data={"alias": "AMZN MKTP"}, follow_redirects=False)

    response = client.post(
        "/clients/1/vendors/2/aliases",
        data={"alias": "AMZN MKTP"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert "already used by vendor" in response.text


def test_archive_and_restore_vendor(client):
    client.post(
        "/clients/1/vendors",
        data={"name": "Landlord", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    client.post("/clients/1/vendors/1/archive", follow_redirects=False)
    assert "No vendors yet" in client.get("/clients/1/vendors").text
    assert "Landlord" in client.get("/clients/1/vendors?show_archived=1").text

    client.post("/clients/1/vendors/1/restore", follow_redirects=False)
    assert "Landlord" in client.get("/clients/1/vendors").text


def test_missing_vendor_is_not_found(client):
    response = client.get("/clients/1/vendors/999")

    assert response.status_code == 404
    assert "Vendor not found." in response.text


def test_vendors_for_missing_client_are_not_found(client):
    response = client.get("/clients/999/vendors")

    assert response.status_code == 404
