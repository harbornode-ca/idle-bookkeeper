import io

import pytest

from helpers import stub_extractor

from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import statements as service
from ibk.worker import JobWorker, recover_jobs

PDF = b"%PDF-1.4\n%worker test\n"


@pytest.fixture
def setup(tmp_path):
    database = tmp_path / "db" / "ibk.db"
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    conn = connect(database)
    migrate(conn)
    client_id = clients_service.create_client(conn, "Acme Ltd")
    account_id = clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "1234")
    yield conn, database, upload_dir, client_id, account_id
    conn.close()


def job_status(conn, statement_id):
    return conn.execute(
        "SELECT status, attempts, last_error FROM jobs WHERE statement_id = ? ORDER BY id DESC LIMIT 1",
        (statement_id,),
    ).fetchone()


def test_run_once_returns_false_when_queue_is_empty(setup):
    _, database, upload_dir, _, _ = setup

    assert JobWorker(database, upload_dir, stub_extractor).run_once() is False


def test_run_once_processes_a_queued_statement(setup):
    conn, database, upload_dir, client_id, account_id = setup
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "jan.pdf", io.BytesIO(PDF)
    )

    assert JobWorker(database, upload_dir, stub_extractor).run_once() is True

    assert service.get_statement(conn, client_id, statement_id).status == service.STATUS_EXTRACTED
    job = job_status(conn, statement_id)
    assert (job["status"], job["attempts"]) == ("done", 1)


def test_failed_job_marks_statement_failed_and_can_be_retried(setup):
    conn, database, upload_dir, client_id, account_id = setup
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "jan.pdf", io.BytesIO(PDF)
    )
    next(upload_dir.rglob("*.pdf")).unlink()

    JobWorker(database, upload_dir, stub_extractor).run_once()

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_FAILED
    assert "missing or has changed" in statement.error
    assert job_status(conn, statement_id)["status"] == "failed"

    service.retry_statement(conn, client_id, statement_id)
    assert JobWorker(database, upload_dir, stub_extractor).run_once() is True
    job = job_status(conn, statement_id)
    assert job["status"] == "failed"
    assert job["attempts"] == 1


def test_recover_jobs_requeues_interrupted_work(setup):
    conn, database, upload_dir, client_id, account_id = setup
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "jan.pdf", io.BytesIO(PDF)
    )
    conn.execute("UPDATE jobs SET status = 'running'")
    conn.execute("UPDATE statements SET status = 'processing' WHERE id = ?", (statement_id,))
    conn.commit()

    recover_jobs(conn)

    assert job_status(conn, statement_id)["status"] == "queued"
    assert service.get_statement(conn, client_id, statement_id).status == service.STATUS_UPLOADED


def test_jobs_run_in_order(setup):
    conn, database, upload_dir, client_id, account_id = setup
    first = service.save_upload(conn, upload_dir, 50, client_id, account_id, "a.pdf", io.BytesIO(PDF))
    second = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "b.pdf", io.BytesIO(PDF + b"2")
    )

    worker = JobWorker(database, upload_dir, stub_extractor)
    worker.run_once()

    assert service.get_statement(conn, client_id, first).status == service.STATUS_EXTRACTED
    assert service.get_statement(conn, client_id, second).status == service.STATUS_UPLOADED
