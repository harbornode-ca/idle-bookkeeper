import re

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config

PDF = b"%PDF-1.4\n%navigation test\n"


@pytest.fixture
def http(tmp_path, extractor):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False, extractor=extractor)) as test_client:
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


def test_main_page_table_has_name_status_and_open(http):
    add_client(http)

    text = http.get("/").text

    assert "Acme Ltd" in text
    assert ">Active<" in text
    assert 'role="button" href="/clients/1">Open</a>' in text


def test_main_page_archive_button_is_left_of_open(http):
    add_client(http)

    text = http.get("/").text

    assert 'action="/clients/1/archive"' in text
    assert text.index(">Archive</button>") < text.index(">Open</a>")


def test_archive_toggle_archives_and_activates(http):
    add_client(http)

    http.post("/clients/1/archive", data={"show_archived": ""}, follow_redirects=False)
    archived = http.get("/?show_archived=1").text
    assert ">Activate</button>" in archived
    assert 'action="/clients/1/restore"' in archived

    response = http.post(
        "/clients/1/restore", data={"show_archived": "1"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/?show_archived=1"
    assert ">Archive</button>" in http.get("/").text


def test_activate_from_client_page_stays_on_client_page(http):
    add_client(http)
    http.post("/clients/1/archive", data={"origin": "client"}, follow_redirects=False)

    response = http.post(
        "/clients/1/restore", data={"origin": "client"}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/clients/1"
    assert 'name="origin" value="client"' in http.get("/clients/1").text


def test_archive_from_client_page_returns_to_main_screen(http):
    add_client(http)

    response = http.post(
        "/clients/1/archive", data={"origin": "client"}, follow_redirects=False
    )

    assert response.headers["location"] == "/"


def test_archive_from_archived_view_returns_to_archived_view(http):
    add_client(http)

    response = http.post(
        "/clients/1/archive", data={"show_archived": "1"}, follow_redirects=False
    )

    assert response.headers["location"] == "/?show_archived=1"


def test_main_page_does_not_show_accounts_or_upload_columns(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/").text

    assert "TD Chequing" not in text
    assert "Upload statements" not in text
    assert "<th>Statement dates</th>" not in text


def test_main_page_has_add_client_button_and_dialog(http):
    text = http.get("/").text

    assert 'data-open-dialog="add-client"' in text
    assert '<dialog id="add-client"' in text
    assert 'action="/clients"' in text


def test_main_page_shows_empty_state(http):
    response = http.get("/")

    assert "No clients yet" in response.text


def test_failed_add_client_reopens_dialog_with_error(http):
    response = http.post("/clients", data={"name": " ", "date_input_format": "auto"})

    assert response.status_code == 400
    assert '<dialog id="add-client" open>' in response.text
    assert "Client name is required." in response.text


def test_show_archived_renders_archived_clients(http):
    add_client(http)
    add_account(http, name="TD Chequing")
    http.post("/clients/1/archive", follow_redirects=False)

    response = http.get("/?show_archived=1")

    assert response.status_code == 200
    assert "Acme Ltd" in response.text
    assert ">Archived<" in response.text


def test_show_archived_renders_client_with_archived_account(http):
    add_client(http)
    add_account(http, name="TD Chequing")
    http.post("/clients/1/accounts/1/archive", follow_redirects=False)
    http.post("/clients/1/archive", follow_redirects=False)

    assert http.get("/?show_archived=1").status_code == 200


def test_overview_cards_show_counts_and_manage_buttons(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1").text

    assert "Bank / Credit accounts" in text
    assert "Expense accounts" in text
    assert "Vendors" in text
    assert 'role="button" href="/clients/1/accounts">Manage</a>' in text
    assert 'role="button" href="/clients/1/expense-accounts">Manage</a>' in text
    assert 'role="button" href="/clients/1/vendors">Manage</a>' in text


def test_overview_archive_button_is_at_bottom(http):
    add_client(http)

    text = http.get("/clients/1").text

    assert ">Archive Client</button>" in text
    assert text.index(">Archive Client</button>") > text.index('id="upload"')
    assert "·" not in text.split("<h1>")[1].split("</h1>")[0]


def test_overview_cards_do_not_list_accounts(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1").text

    assert "<li>TD Chequing" not in text
    assert text.count("TD Chequing") == 1  # only the upload account dropdown


def test_overview_statements_box_has_four_counts(http):
    add_client(http)

    text = http.get("/clients/1").text

    assert '<article class="statements-box">' in text
    for label in ("Ready", "Processing", "Pending", "Complete"):
        assert f"<small>{label}</small>" in text


def test_statement_counts_follow_processing(http):
    add_client(http)
    add_account(http)
    http.post(
        "/clients/1/statements",
        data={"account_id": "1"},
        files=[("files", ("jan.pdf", PDF, "application/pdf"))],
    )

    processing = http.get("/clients/1").text
    assert _stat(processing, "Processing") == 1
    assert _stat(processing, "Ready") == 0

    http.app.state.worker.run_once()

    ready = http.get("/clients/1").text
    assert _stat(ready, "Ready") == 1
    assert _stat(ready, "Processing") == 0


def test_overview_disables_upload_without_accounts(http):
    add_client(http)

    response = http.get("/clients/1")

    assert "no active bank or credit account" in response.text
    assert "disabled" in upload_button(response.text)


def test_overview_enables_upload_with_an_account(http):
    add_client(http)
    add_account(http)

    response = http.get("/clients/1")

    assert "no active bank or credit account" not in response.text
    assert "disabled" not in upload_button(response.text)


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


def test_accounts_page_has_add_dialog_and_edit_dialog_per_account(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1/accounts").text

    assert 'data-open-dialog="add-account"' in text
    assert '<dialog id="add-account"' in text
    assert 'data-open-dialog="edit-account-1"' in text
    assert '<dialog id="edit-account-1"' in text


def test_accounts_row_buttons_put_archive_left_of_edit(http):
    add_client(http)
    add_account(http, name="TD Chequing")

    text = http.get("/clients/1/accounts").text

    assert text.index(">Archive</button>") < text.index('data-open-dialog="edit-account-1">Edit')


def test_accounts_show_archived_link_and_archived_accounts(http):
    add_client(http)
    add_account(http, name="Old Card")
    http.post("/clients/1/accounts/1/archive", data={"show_archived": ""}, follow_redirects=False)

    active = http.get("/clients/1/accounts").text
    archived = http.get("/clients/1/accounts?show_archived=1").text

    assert "Old Card" not in active
    assert "Old Card" in archived
    assert ">Activate</button>" in archived
    assert 'href="/clients/1/accounts?show_archived=1"' in active


def test_failed_edit_reopens_that_account_dialog(http):
    add_client(http)
    add_account(http, name="TD Chequing")
    add_account(http, name="Visa")

    response = http.post(
        "/clients/1/accounts/1",
        data={"name": "Visa", "account_type": "Bank", "currency": "CAD", "last4": "1234"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert '<dialog id="edit-account-1" open>' in response.text
    assert '<dialog id="edit-account-2" open>' not in response.text


def test_failed_add_reopens_add_dialog(http):
    add_client(http)

    response = http.post(
        "/clients/1/accounts",
        data={"name": "", "account_type": "Bank", "currency": "CAD", "last4": "1234"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert '<dialog id="add-account" open>' in response.text
    assert "Account name is required." in response.text


def test_expense_page_has_table_add_show_archived_and_dialogs(http):
    add_client(http)

    text = http.get("/clients/1/expense-accounts").text

    assert "<th>Number</th>" in text
    assert "<td>8521</td>" in text
    assert 'data-open-dialog="add-expense"' in text
    assert '<dialog id="add-expense"' in text
    assert 'data-open-dialog="edit-expense-1"' in text
    assert 'href="/clients/1/expense-accounts?show_archived=1"' in text


def test_expense_row_buttons_put_archive_left_of_edit(http):
    add_client(http)

    text = http.get("/clients/1/expense-accounts").text

    assert text.index(">Archive</button>") < text.index('data-open-dialog="edit-expense-1">Edit')


def test_failed_expense_edit_reopens_its_dialog(http):
    add_client(http)

    response = http.post(
        "/clients/1/expense-accounts/1",
        data={"name": "Utilities"},
        follow_redirects=False,
    )

    assert response.status_code == 400
    assert '<dialog id="edit-expense-1" open>' in response.text


def test_show_archived_link_shows_count_only_when_hidden(http):
    add_client(http)
    add_account(http, name="Old Card")
    http.post("/clients/1/accounts/1/archive", data={"show_archived": ""}, follow_redirects=False)

    hidden = http.get("/clients/1/accounts").text
    shown = http.get("/clients/1/accounts?show_archived=1").text

    assert "Show archived (1)</a>" in hidden
    assert "Show archived" not in shown
    assert "Hide archived</a>" in shown


def test_main_page_show_archived_count(http):
    add_client(http, name="Acme Ltd")
    add_client(http, name="Other Co")
    http.post("/clients/1/archive", data={"show_archived": ""}, follow_redirects=False)

    assert "Show archived (1)</a>" in http.get("/").text
    assert "Hide archived</a>" in http.get("/?show_archived=1").text


def test_breadcrumb_returns_to_main_page(http):
    add_client(http)

    assert 'href="/"' in http.get("/clients/1/accounts").text


def _stat(html, label):
    match = re.search(rf"<small>{label}</small>\s*<p class=\"card-count\">(\d+)</p>", html)
    assert match is not None, label
    return int(match.group(1))
