import io
from pathlib import Path

import pytest

from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import statements as service
from ibk.services.extraction.models import ExtractionResult, PageRecord
from ibk.services.extraction.pipeline import extract_document
from ibk.worker import JobWorker

TESTING = Path(__file__).resolve().parents[1] / "testing"
CREDIT_SAMPLE = TESTING / "credit-statement.pdf"
BANK_SAMPLE = TESTING / "bank-statement.pdf"


def text_extractor(path: Path, account_type: str, date_input_format: str = "auto") -> ExtractionResult:
    return extract_document(path, account_type, None)


@pytest.fixture
def setup(tmp_path):
    database = tmp_path / "db" / "ibk.db"
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    conn = connect(database)
    migrate(conn)
    client_id = clients_service.create_client(conn, "Acme Ltd")
    yield conn, database, upload_dir, client_id
    conn.close()


def add_account(conn, client_id, account_type):
    return clients_service.create_account(conn, client_id, "Main", account_type, "CAD", "7888")


def upload_file(conn, upload_dir, client_id, account_id, path: Path):
    return service.save_upload(
        conn, upload_dir, 50, client_id, account_id, path.name, io.BytesIO(path.read_bytes())
    )


@pytest.mark.skipif(not CREDIT_SAMPLE.exists(), reason="credit sample not present")
def test_credit_statement_is_extracted_and_stored(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Credit")
    statement_id = upload_file(conn, upload_dir, client_id, account_id, CREDIT_SAMPLE)

    JobWorker(database, upload_dir, text_extractor).run_once()

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_EXTRACTED
    assert statement.error is None
    period = conn.execute(
        "SELECT reconciled, reconcile_message, debit_total_cents, credit_total_cents "
        "FROM statement_periods WHERE statement_id = ?",
        (statement_id,),
    ).fetchone()
    assert period["reconciled"] == 1
    assert period["debit_total_cents"] == 497486
    assert period["credit_total_cents"] == 639000
    rows = service.list_transactions(conn, client_id, statement_id)
    assert len(rows) == 144
    assert sum(r["amount_cents"] for r in rows if r["direction"] == "debit") == 497486
    pages = conn.execute(
        "SELECT COUNT(*) FROM extraction_pages WHERE statement_id = ?", (statement_id,)
    ).fetchone()[0]
    assert pages == 6


@pytest.mark.skipif(not CREDIT_SAMPLE.exists(), reason="credit sample not present")
def test_wrong_account_type_flags_statement_for_review(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = upload_file(conn, upload_dir, client_id, account_id, CREDIT_SAMPLE)

    JobWorker(database, upload_dir, text_extractor).run_once()

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_NEEDS_REVIEW
    assert "balance" in statement.error


@pytest.mark.skipif(not BANK_SAMPLE.exists(), reason="bank sample not present")
def test_scanned_pdf_without_ocr_fails_with_a_clear_message(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = upload_file(conn, upload_dir, client_id, account_id, BANK_SAMPLE)

    JobWorker(database, upload_dir, text_extractor).run_once()

    statement = service.get_statement(conn, client_id, statement_id)
    assert statement.status == service.STATUS_FAILED
    assert "OCR" in statement.error


def test_document_without_statements_needs_review(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Credit")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "empty.pdf", io.BytesIO(b"%PDF-1.4 x")
    )

    status = service.store_extraction(conn, statement_id, ExtractionResult())

    assert status == service.STATUS_NEEDS_REVIEW
    assert "No statement transactions" in service.get_statement(conn, client_id, statement_id).error


def test_reextraction_replaces_previous_results(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Credit")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "x.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    service.store_extraction(conn, statement_id, ExtractionResult())
    service.store_extraction(conn, statement_id, ExtractionResult())

    count = conn.execute(
        "SELECT COUNT(*) FROM extraction_pages WHERE statement_id = ?", (statement_id,)
    ).fetchone()[0]
    assert count == 0


def test_ocr_tokens_are_stored_per_page_and_per_statement(setup):
    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "scan.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    result = ExtractionResult(
        pages=[
            PageRecord(1, "vision", "statement", "{}", tokens=1200),
            PageRecord(2, "vision", "cheque", "{}", tokens=800),
        ]
    )

    service.store_extraction(conn, statement_id, result)

    assert conn.execute(
        "SELECT ocr_tokens FROM statements WHERE id = ?", (statement_id,)
    ).fetchone()[0] == 2000
    stored = conn.execute(
        "SELECT page_no, tokens FROM extraction_pages WHERE statement_id = ? ORDER BY page_no",
        (statement_id,),
    ).fetchall()
    assert [(row["page_no"], row["tokens"]) for row in stored] == [(1, 1200), (2, 800)]


def test_discarded_statement_is_recorded_but_not_counted(setup):
    from ibk.services.extraction.models import ParsedStatement
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Credit")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "x.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    overlapping = ParsedStatement(
        source="text",
        period_start=date(2025, 9, 1),
        period_end=date(2025, 9, 30),
        discarded_reason="Overlaps a statement for 2025-08-29 to 2025-09-29",
    )

    status = service.store_extraction(conn, statement_id, ExtractionResult(statements=[overlapping]))

    assert status == service.STATUS_NEEDS_REVIEW
    row = conn.execute(
        "SELECT discarded, reconcile_message FROM statement_periods WHERE statement_id = ?",
        (statement_id,),
    ).fetchone()
    assert row["discarded"] == 1
    assert row["reconcile_message"].startswith("Discarded: Overlaps")


def test_online_transactions_are_stored_and_do_not_affect_status(setup):
    from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Credit")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "x.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    reconciled = ParsedStatement(
        source="text",
        period_start=date(2025, 8, 29),
        period_end=date(2025, 9, 29),
        opening_cents=10000,
        closing_cents=10000,
        debit_count=0,
        debit_total_cents=0,
        credit_count=0,
        credit_total_cents=0,
    )
    online = ParsedStatement(source="web")
    online.transactions = [
        ParsedTransaction(printed_date="Oct 02, 2025", description="IH221", direction="credit",
                          amount_cents=1000000, txn_date=date(2025, 10, 2))
    ]

    status = service.store_extraction(
        conn, statement_id, ExtractionResult(statements=[reconciled, online])
    )

    assert status == service.STATUS_EXTRACTED
    rows = service.list_transactions(conn, client_id, statement_id)
    assert [r["description"] for r in rows] == ["IH221"]


def test_cheque_transactions_are_stored_with_confidence(setup):
    from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "cheques.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    clean = ParsedTransaction(
        printed_date="24/03/2025", description="E.M.E Engineering Inc", direction="debit",
        amount_cents=397760, cheque_no="0019", txn_date=date(2025, 3, 24),
        payee="E.M.E Engineering Inc", memo="INV 1062",
    )
    flagged = ParsedTransaction(
        printed_date="04/03/2025", description="Landlord Co", direction="debit",
        amount_cents=150000, cheque_no="0020", txn_date=date(2025, 3, 4),
        payee="Landlord Co", low_confidence=True,
        confidence_notes="amount differs between numerals and words",
    )
    cheques = ParsedStatement(source="cheque", pages=[1], transactions=[clean, flagged])

    status = service.store_extraction(conn, statement_id, ExtractionResult(statements=[cheques]))

    assert status == service.STATUS_NEEDS_REVIEW
    error = service.get_statement(conn, client_id, statement_id).error
    assert "Cheque 0020" in error
    rows = service.list_transactions(conn, client_id, statement_id)
    assert rows[0]["payee"] == "Landlord Co"
    assert rows[1]["memo"] == "INV 1062"
    assert rows[1]["low_confidence"] == 0


def test_clean_cheques_only_file_is_extracted(setup):
    from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "cheque.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    txn = ParsedTransaction(
        printed_date="24/03/2025", description="E.M.E Engineering Inc", direction="debit",
        amount_cents=397760, cheque_no="0019", txn_date=date(2025, 3, 24),
        payee="E.M.E Engineering Inc",
    )
    cheques = ParsedStatement(source="cheque", pages=[1], transactions=[txn])

    status = service.store_extraction(conn, statement_id, ExtractionResult(statements=[cheques]))

    assert status == service.STATUS_EXTRACTED


def test_refresh_stored_errors_formats_existing_messages(setup):
    from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "x.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    conn.execute(
        "UPDATE statements SET status = 'needs_review', "
        "error = 'balance: found 116292, statement shows 127400' WHERE id = ?",
        (statement_id,),
    )
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, "
        "opening_cents, closing_cents, debit_count, debit_total_cents, credit_count, "
        "credit_total_cents, source, reconciled, reconcile_message) VALUES "
        "(?, 1, '2025-08-29', '2025-09-29', 380915, 127400, 1, 264623, 0, 0, 'vision', 0, "
        "'balance: found 116292, statement shows 127400')",
        (statement_id,),
    )
    period_id = cursor.lastrowid
    conn.execute(
        "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
        "amount_cents) VALUES (?, ?, '2025-09-05', 'SHOP', 'debit', 264623)",
        (period_id, statement_id),
    )
    conn.commit()

    updated = service.refresh_stored_errors(conn)

    error = service.get_statement(conn, client_id, statement_id).error
    assert updated == 1
    assert "found $1,162.92" in error
    assert "shows $1,274.00" in error
    assert "116292" not in error
    message = conn.execute(
        "SELECT reconcile_message FROM statement_periods WHERE id = ?", (period_id,)
    ).fetchone()[0]
    assert "$1,162.92" in message


def test_refresh_stored_errors_preserves_cheque_segments(setup):
    from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
    from datetime import date

    conn, database, upload_dir, client_id = setup
    account_id = add_account(conn, client_id, "Bank")
    statement_id = service.save_upload(
        conn, upload_dir, 50, client_id, account_id, "x.pdf", io.BytesIO(b"%PDF-1.4 x")
    )
    conn.execute(
        "UPDATE statements SET status = 'needs_review', error = "
        "'balance: found 100, statement shows 200; Cheque 0020: payee unreadable' WHERE id = ?",
        (statement_id,),
    )
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, "
        "opening_cents, closing_cents, debit_count, debit_total_cents, credit_count, "
        "credit_total_cents, source, reconciled, reconcile_message, discarded) VALUES "
        "(?, 1, '2025-08-29', '2025-09-29', 10000, 20000, 0, 0, 0, 0, 'vision', 0, 'stale', 0)",
        (statement_id,),
    )
    conn.commit()

    service.refresh_stored_errors(conn)

    error = service.get_statement(conn, client_id, statement_id).error
    assert "Cheque 0020: payee unreadable" in error
    assert "$100.00" in error and "$200.00" in error
