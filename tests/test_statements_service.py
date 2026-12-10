import io

import pytest

from helpers import stub_extractor
from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import statements as service
from ibk.services.clients import NotFoundError, ValidationError

PDF = b"%PDF-1.4\n%fake statement\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake image"
JPG = b"\xff\xd8\xff" + b"fake image"


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db" / "ibk.db")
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
def client_and_account(conn):
    client_id = clients_service.create_client(conn, "Acme Ltd")
    account_id = clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "1234")
    return client_id, account_id


def upload(conn, upload_dir, client_id, account_id, name, data, max_mb=50):
    return service.save_upload(
        conn, upload_dir, max_mb, client_id, account_id, name, io.BytesIO(data)
    )


def job_count(conn, status):
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE status = ?", (status,)).fetchone()[0]


def test_upload_stores_file_and_queues_job(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account

    statement_id = upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_UPLOADED
    assert statement.original_filename == "jan.pdf"
    assert statement.account_name == "Chequing"
    assert statement.size_bytes == len(PDF)
    stored = list((upload_dir / str(client_id)).iterdir())
    assert len(stored) == 1 and stored[0].suffix == ".pdf"
    assert stored[0].read_bytes() == PDF
    assert job_count(conn, "queued") == 1


def test_stored_filename_is_generated_not_user_supplied(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account

    upload(conn, upload_dir, client_id, account_id, "../../etc/evil.pdf", PDF)

    assert not (upload_dir.parent / "etc").exists()
    assert {p.name for p in (upload_dir / str(client_id)).iterdir()} != {"evil.pdf"}
    row = conn.execute("SELECT original_filename, stored_path FROM statements").fetchone()
    assert row["original_filename"] == "evil.pdf"
    assert "evil" not in row["stored_path"]


@pytest.mark.parametrize(("name", "data"), [("a.png", PNG), ("a.jpg", JPG), ("a.JPEG", JPG)])
def test_images_are_accepted(conn, upload_dir, client_and_account, name, data):
    client_id, account_id = client_and_account

    statement_id = upload(conn, upload_dir, client_id, account_id, name, data)

    assert service.get_statement(conn, client_id, statement_id).original_filename == name


def test_unsupported_extension_is_rejected(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account

    with pytest.raises(ValidationError, match="Only PDF, PNG, and JPEG"):
        upload(conn, upload_dir, client_id, account_id, "data.csv", b"a,b,c")


def test_contents_must_match_extension(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account

    with pytest.raises(ValidationError, match="do not match its extension"):
        upload(conn, upload_dir, client_id, account_id, "fake.pdf", PNG)


def test_empty_file_is_rejected(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account

    with pytest.raises(ValidationError, match="empty"):
        upload(conn, upload_dir, client_id, account_id, "empty.pdf", b"")


def test_file_over_limit_is_rejected_and_not_kept(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    big = b"%PDF-" + b"0" * (1024 * 1024 + 1)

    with pytest.raises(ValidationError, match="1 MB limit"):
        upload(conn, upload_dir, client_id, account_id, "big.pdf", big, max_mb=1)

    assert not list(upload_dir.rglob("*.pdf"))
    assert not list((upload_dir / "staging").glob("*"))
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 0


def test_duplicate_content_is_rejected_per_client(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)

    with pytest.raises(ValidationError, match="already uploaded as 'jan.pdf'"):
        upload(conn, upload_dir, client_id, account_id, "copy.pdf", PDF)

    other = clients_service.create_client(conn, "Other Co")
    other_account = clients_service.create_account(conn, other, "Chequing", "Bank", "CAD", "9999")
    upload(conn, upload_dir, other, other_account, "jan.pdf", PDF)


def test_account_must_belong_to_client_and_be_active(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    other = clients_service.create_client(conn, "Other Co")
    other_account = clients_service.create_account(conn, other, "Visa", "Credit", "CAD", "5555")
    clients_service.set_account_archived(conn, client_id, account_id, True)

    with pytest.raises(ValidationError, match="active account"):
        upload(conn, upload_dir, client_id, other_account, "a.pdf", PDF)
    with pytest.raises(ValidationError, match="active account"):
        upload(conn, upload_dir, client_id, account_id, "a.pdf", PDF)
    with pytest.raises(ValidationError, match="active account"):
        upload(conn, upload_dir, client_id, None, "a.pdf", PDF)


def test_listing_is_scoped_to_client(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)
    other = clients_service.create_client(conn, "Other Co")

    assert len(service.list_statements(conn, client_id)) == 1
    assert service.list_statements(conn, other) == []
    with pytest.raises(NotFoundError):
        service.get_statement(conn, other, 1)


def test_process_statement_marks_extracted_when_file_is_intact(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    statement_id = upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)

    service.process_statement(conn, upload_dir, statement_id, stub_extractor)

    assert service.get_statement(conn, client_id, statement_id).status == service.STATUS_EXTRACTED


def test_process_statement_fails_when_file_changed(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    statement_id = upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)
    stored = next((upload_dir / str(client_id)).iterdir())
    stored.write_bytes(b"%PDF-tampered")

    with pytest.raises(RuntimeError, match="missing or has changed"):
        service.process_statement(conn, upload_dir, statement_id, stub_extractor)


def test_retry_only_allowed_for_failed_statements(conn, upload_dir, client_and_account):
    client_id, account_id = client_and_account
    statement_id = upload(conn, upload_dir, client_id, account_id, "jan.pdf", PDF)

    with pytest.raises(ValidationError, match="Only failed"):
        service.retry_statement(conn, client_id, statement_id)

    service.mark_statement_failed(conn, statement_id, "boom")
    service.retry_statement(conn, client_id, statement_id)

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_UPLOADED
    assert statement.error is None
    assert job_count(conn, "queued") == 2
