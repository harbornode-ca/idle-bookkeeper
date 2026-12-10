import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config
from ibk.db import connect
from ibk.services import statements as service

PDF = b"%PDF-1.4\n%route test\n"
PNG = b"\x89PNG\r\n\x1a\nroute"


@pytest.fixture
def http(tmp_path, extractor):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False, extractor=extractor)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd", "date_input_format": "auto"})
        test_client.post(
            "/clients/1/accounts",
            data={"name": "Chequing", "account_type": "Bank", "currency": "CAD", "last4": "1234"},
        )
        yield test_client


def upload(http, files, account_id="1"):
    return http.post(
        "/clients/1/statements",
        data={"account_id": account_id},
        files=[("files", (name, data, mime)) for name, data, mime in files],
    )


def test_statements_page_shows_empty_state(http):
    response = http.get("/clients/1/statements")

    assert response.status_code == 200
    assert "No statements uploaded yet" in response.text


def test_overview_shows_upload_form_and_script(http):
    response = http.get("/clients/1")

    assert 'name="files" multiple' in response.text
    assert "data-dropzone" in response.text
    assert "js/upload.js" in response.text


def test_client_page_links_to_statements(http):
    assert 'href="/clients/1/statements"' in http.get("/clients/1").text


def test_multiple_files_are_uploaded_in_one_request(http):
    response = upload(
        http,
        [
            ("jan.pdf", PDF, "application/pdf"),
            ("cheque.png", PNG, "image/png"),
        ],
    )

    assert response.status_code == 200
    assert "jan.pdf" in response.text and "cheque.png" in response.text
    assert response.text.count("Uploaded and queued.") == 2
    assert "Extracted" not in response.text


def test_mixed_batch_reports_each_file(http):
    response = upload(
        http,
        [
            ("jan.pdf", PDF, "application/pdf"),
            ("notes.txt", b"hello", "text/plain"),
        ],
    )

    assert response.status_code == 200
    assert "Uploaded and queued." in response.text
    assert "Only PDF, PNG, and JPEG files are accepted." in response.text


def test_batch_with_only_failures_returns_400(http):
    response = upload(http, [("notes.txt", b"hello", "text/plain")])

    assert response.status_code == 400


def test_duplicate_upload_is_reported(http):
    upload(http, [("jan.pdf", PDF, "application/pdf")])

    response = upload(http, [("copy.pdf", PDF, "application/pdf")])

    assert response.status_code == 400
    assert "already uploaded as" in response.text


def test_upload_without_files_shows_error(http):
    response = http.post("/clients/1/statements", data={"account_id": "1"})

    assert response.status_code == 400
    assert "Choose at least one file" in response.text


def test_upload_without_account_shows_error(http):
    response = upload(http, [("jan.pdf", PDF, "application/pdf")], account_id="")

    assert response.status_code == 400
    assert "Choose an account" in response.text


def test_status_table_partial_polls_while_active(http):
    upload(http, [("jan.pdf", PDF, "application/pdf")])

    response = http.get("/clients/1/statements/table")

    assert response.status_code == 200
    assert 'hx-trigger="every 2s"' in response.text
    assert "jan.pdf" in response.text


def test_status_table_stops_polling_when_nothing_is_active(http):
    upload(http, [("jan.pdf", PDF, "application/pdf")])
    worker = http.app.state.worker
    worker.run_once()

    response = http.get("/clients/1/statements/table")

    assert "hx-trigger" not in response.text
    assert "Extracted" in response.text


def test_retry_requeues_failed_statement(http):
    upload(http, [("jan.pdf", PDF, "application/pdf")])
    http.app.state.worker.run_once()

    conn = connect(http.app.state.config.database_path)
    service.mark_statement_failed(conn, 1, "boom")
    conn.close()

    response = http.post("/clients/1/statements/1/retry", follow_redirects=False)

    assert response.status_code == 303
    assert "Uploaded, queued" in http.get("/clients/1/statements").text


def test_retry_of_non_failed_statement_shows_error(http):
    upload(http, [("jan.pdf", PDF, "application/pdf")])

    response = http.post("/clients/1/statements/1/retry", follow_redirects=False)

    assert response.status_code == 400
    assert "Only failed statements can be retried." in response.text


def test_missing_statement_is_not_found(http):
    response = http.post("/clients/1/statements/999/retry", follow_redirects=False)

    assert response.status_code == 404


def test_statements_for_missing_client_are_not_found(http):
    response = http.get("/clients/999/statements")

    assert response.status_code == 404
