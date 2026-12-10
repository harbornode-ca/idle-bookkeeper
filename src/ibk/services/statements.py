from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import BinaryIO

from ibk.services.clients import NotFoundError, ValidationError, get_client
from ibk.services.extraction.models import ExtractionResult, ParsedStatement, ParsedTransaction
from ibk.services.extraction.reconcile import Check, describe, is_reconciled, reconcile

Extractor = Callable[[Path, str, str], ExtractionResult]

CHUNK_SIZE = 1024 * 1024
MAX_NAME_LENGTH = 200
JOB_PROCESS_STATEMENT = "process_statement"

STATUS_UPLOADED = "uploaded"
STATUS_PROCESSING = "processing"
STATUS_EXTRACTED = "extracted"
STATUS_NEEDS_REVIEW = "needs_review"
STATUS_FAILED = "failed"
STATUS_EXPORTED = "exported"

STATUS_LABELS: dict[str, str] = {
    STATUS_UPLOADED: "Uploaded, queued",
    STATUS_PROCESSING: "Processing",
    STATUS_EXTRACTED: "Extracted",
    STATUS_NEEDS_REVIEW: "Needs review",
    STATUS_FAILED: "Pending",
    STATUS_EXPORTED: "Exported",
}
ACTIVE_STATUSES = (STATUS_UPLOADED, STATUS_PROCESSING)

# extension -> (content type, required leading bytes)
FILE_TYPES: dict[str, tuple[str, bytes]] = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
}

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Statement:
    id: int
    client_id: int
    account_id: int
    account_name: str
    original_filename: str
    size_bytes: int
    status: str
    error: str | None
    created_at: str
    txn_count: int = 0
    unmatched_count: int = 0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Statement:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            account_id=row["account_id"],
            account_name=row["account_name"],
            original_filename=row["original_filename"],
            size_bytes=row["size_bytes"],
            status=row["status"],
            error=row["error"],
            created_at=row["created_at"],
            txn_count=row["txn_count"],
            unmatched_count=row["unmatched_count"],
        )


_STATEMENT_SELECT = (
    "SELECT s.id, s.client_id, s.account_id, a.name AS account_name, s.original_filename, "
    "s.size_bytes, s.status, s.error, s.created_at, s.stored_path, s.sha256, "
    "(SELECT COUNT(*) FROM transactions t WHERE t.statement_id = s.id) AS txn_count, "
    "(SELECT COUNT(*) FROM transactions t WHERE t.statement_id = s.id AND t.excluded = 0 "
    "AND (t.vendor_id IS NULL OR t.expense_account_id IS NULL)) AS unmatched_count "
    "FROM statements s JOIN accounts a ON a.id = s.account_id"
)


def list_statements(conn: sqlite3.Connection, client_id: int) -> list[Statement]:
    get_client(conn, client_id)
    rows = conn.execute(
        _STATEMENT_SELECT + " WHERE s.client_id = ? ORDER BY s.id DESC",
        (client_id,),
    )
    return [Statement.from_row(row) for row in rows]


def get_statement(conn: sqlite3.Connection, client_id: int, statement_id: int) -> Statement:
    row = conn.execute(
        _STATEMENT_SELECT + " WHERE s.id = ? AND s.client_id = ?",
        (statement_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Statement not found.")
    return Statement.from_row(row)


def save_upload(
    conn: sqlite3.Connection,
    upload_dir: Path,
    max_upload_mb: int,
    client_id: int,
    account_id: int | None,
    filename: str,
    source: BinaryIO,
) -> int:
    get_client(conn, client_id)
    if account_id is None or not _is_active_account(conn, client_id, account_id):
        raise ValidationError("Choose an active account for these statements.")

    display_name = _display_name(filename)
    extension = Path(display_name).suffix.lower()
    if extension not in FILE_TYPES:
        raise ValidationError("Only PDF, PNG, and JPEG files are accepted.")
    content_type, magic = FILE_TYPES[extension]

    max_bytes = max_upload_mb * 1024 * 1024
    staging_dir = upload_dir / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    staging = staging_dir / f"{uuid.uuid4().hex}.part"

    final: Path | None = None
    try:
        digest = hashlib.sha256()
        size = 0
        head = b""
        with staging.open("wb") as out:
            while chunk := source.read(CHUNK_SIZE):
                size += len(chunk)
                if size > max_bytes:
                    raise ValidationError(f"File is larger than the {max_upload_mb} MB limit.")
                if len(head) < len(magic):
                    head += chunk[: len(magic)]
                digest.update(chunk)
                out.write(chunk)

        if size == 0:
            raise ValidationError("File is empty.")
        if not head.startswith(magic):
            raise ValidationError("File contents do not match its extension.")

        sha256 = digest.hexdigest()
        duplicate = conn.execute(
            "SELECT original_filename FROM statements WHERE client_id = ? AND sha256 = ?",
            (client_id, sha256),
        ).fetchone()
        if duplicate is not None:
            raise ValidationError(
                f"This file was already uploaded as '{duplicate['original_filename']}'."
            )

        stored_path = f"{client_id}/{uuid.uuid4().hex}{extension}"
        final = upload_dir / stored_path
        final.parent.mkdir(parents=True, exist_ok=True)
        staging.replace(final)

        with conn:
            cursor = conn.execute(
                "INSERT INTO statements "
                "(client_id, account_id, original_filename, stored_path, content_type, "
                "size_bytes, sha256, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    client_id,
                    account_id,
                    display_name,
                    stored_path,
                    content_type,
                    size,
                    sha256,
                    STATUS_UPLOADED,
                ),
            )
            statement_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO jobs (statement_id, kind, status) VALUES (?, ?, 'queued')",
                (statement_id, JOB_PROCESS_STATEMENT),
            )
        return statement_id
    except sqlite3.IntegrityError as exc:
        if final is not None:
            final.unlink(missing_ok=True)
        if "sha256" in str(exc):
            raise ValidationError("This file was already uploaded for this client.") from exc
        raise
    except BaseException:
        if final is not None:
            final.unlink(missing_ok=True)
        raise
    finally:
        staging.unlink(missing_ok=True)


def retry_statement(conn: sqlite3.Connection, client_id: int, statement_id: int) -> None:
    statement = get_statement(conn, client_id, statement_id)
    if statement.status != STATUS_FAILED:
        raise ValidationError("Only failed statements can be retried.")

    with conn:
        conn.execute(
            "UPDATE statements SET status = ?, error = NULL, updated_at = datetime('now') "
            "WHERE id = ?",
            (STATUS_UPLOADED, statement_id),
        )
        conn.execute(
            "INSERT INTO jobs (statement_id, kind, status) VALUES (?, ?, 'queued')",
            (statement_id, JOB_PROCESS_STATEMENT),
        )


def process_statement(
    conn: sqlite3.Connection,
    upload_dir: Path,
    statement_id: int,
    extractor: Extractor,
) -> None:
    row = conn.execute(
        "SELECT s.stored_path, s.sha256, a.account_type, a.date_input_format FROM statements s "
        "JOIN accounts a ON a.id = s.account_id WHERE s.id = ?",
        (statement_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError("Statement not found.")

    _set_status(conn, statement_id, STATUS_PROCESSING)

    path = upload_dir / row["stored_path"]
    if not path.is_file() or _sha256_of(path) != row["sha256"]:
        raise RuntimeError("The stored file is missing or has changed.")

    result = extractor(path, row["account_type"], row["date_input_format"] or "auto")
    store_extraction(conn, statement_id, result)


def store_extraction(conn: sqlite3.Connection, statement_id: int, result: ExtractionResult) -> str:
    account_type = _account_type(conn, statement_id)

    with conn:
        conn.execute("DELETE FROM transactions WHERE statement_id = ?", (statement_id,))
        conn.execute("DELETE FROM statement_periods WHERE statement_id = ?", (statement_id,))
        conn.execute("DELETE FROM extraction_pages WHERE statement_id = ?", (statement_id,))
        for page in result.pages:
            conn.execute(
                "INSERT INTO extraction_pages (statement_id, page_no, source, page_type, raw, tokens) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (statement_id, page.page_no, page.source, page.page_type, page.raw, page.tokens),
            )

        considered: list[tuple[ParsedStatement, list[Check]]] = []
        cheque_problems: list[str] = []
        cheque_transactions = 0
        for position, parsed in enumerate(result.statements, start=1):
            if parsed.discarded_reason:
                message = f"Discarded: {parsed.discarded_reason}"
                reconciled = False
            elif parsed.source == "web":
                message = "Online banking page: transactions after the statement periods"
                reconciled = False
            elif parsed.source == "cheque":
                message = parsed.note or f"{len(parsed.transactions)} cheque(s) extracted"
                reconciled = False
                cheque_transactions = len(parsed.transactions)
                if parsed.note:
                    cheque_problems.append(parsed.note)
                for txn in parsed.transactions:
                    if txn.low_confidence:
                        label = txn.cheque_no or txn.description
                        cheque_problems.append(f"Cheque {label}: {txn.confidence_notes}".rstrip(": "))
            else:
                checks = reconcile(parsed, account_type)
                considered.append((parsed, checks))
                message = describe(checks)
                reconciled = is_reconciled(checks)
            _insert_period(conn, statement_id, position, parsed, message, reconciled)

        problems = [
            describe(checks) for _, checks in considered if not is_reconciled(checks)
        ] + cheque_problems
        if considered or cheque_transactions:
            status = STATUS_NEEDS_REVIEW if problems else STATUS_EXTRACTED
            error = "; ".join(problems) if problems else None
        else:
            status = STATUS_NEEDS_REVIEW
            error = "No statement transactions were found in this file."

        conn.execute(
            "UPDATE statements SET status = ?, error = ?, ocr_tokens = ?, "
            "updated_at = datetime('now') WHERE id = ?",
            (status, error, sum(page.tokens for page in result.pages), statement_id),
        )
    return status


def _insert_period(
    conn: sqlite3.Connection,
    statement_id: int,
    position: int,
    parsed: ParsedStatement,
    message: str,
    reconciled: bool,
) -> None:
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, "
        "opening_cents, closing_cents, debit_count, debit_total_cents, credit_count, "
        "credit_total_cents, source, reconciled, reconcile_message, discarded) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            statement_id,
            position,
            parsed.period_start.isoformat() if parsed.period_start else None,
            parsed.period_end.isoformat() if parsed.period_end else None,
            parsed.opening_cents,
            parsed.closing_cents,
            parsed.debit_count,
            parsed.debit_total_cents,
            parsed.credit_count,
            parsed.credit_total_cents,
            parsed.source,
            int(reconciled),
            message,
            int(bool(parsed.discarded_reason)),
        ),
    )
    if parsed.discarded_reason:
        return
    for txn in parsed.transactions:
        conn.execute(
            "INSERT INTO transactions (period_id, statement_id, txn_date, description, "
            "direction, amount_cents, balance_cents, cheque_no, reference, page_no, "
            "payee, memo, low_confidence, confidence_notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cursor.lastrowid,
                statement_id,
                txn.txn_date.isoformat(),
                txn.description,
                txn.direction,
                txn.amount_cents,
                txn.balance_cents,
                txn.cheque_no,
                txn.reference,
                txn.page_no,
                txn.payee,
                txn.memo,
                int(txn.low_confidence),
                txn.confidence_notes,
            ),
        )


def list_transactions(conn: sqlite3.Connection, client_id: int, statement_id: int) -> list[sqlite3.Row]:
    get_statement(conn, client_id, statement_id)
    return conn.execute(
        "SELECT txn_date, description, direction, amount_cents, balance_cents, cheque_no, "
        "reference, page_no, payee, memo, low_confidence, confidence_notes "
        "FROM transactions WHERE statement_id = ? ORDER BY txn_date, id",
        (statement_id,),
    ).fetchall()


def refresh_stored_errors(conn: sqlite3.Connection) -> int:
    """Recompute stored reconciliation messages with current formatting.

    Messages written before money formatting existed show raw cents
    (e.g. "found 116292"). Rebuilding them from the stored period totals
    and transactions keeps every page consistent. Cheque-review segments
    already in the stored error are preserved.
    """
    updated = 0
    rows = conn.execute(
        "SELECT id, error FROM statements WHERE error IS NOT NULL"
    ).fetchall()
    for row in rows:
        new_error = _recomputed_error(conn, row["id"], row["error"])
        if new_error != row["error"]:
            with conn:
                conn.execute(
                    "UPDATE statements SET error = ? WHERE id = ?", (new_error, row["id"])
                )
            updated += 1
    return updated


def _recomputed_error(conn: sqlite3.Connection, statement_id: int, stored: str) -> str | None:
    periods = conn.execute(
        "SELECT * FROM statement_periods WHERE statement_id = ? AND discarded = 0 "
        "AND source IN ('text', 'vision') ORDER BY position",
        (statement_id,),
    ).fetchall()
    if not periods:
        return stored

    account_type = _account_type(conn, statement_id)
    messages: list[str] = []
    for period in periods:
        parsed = _parsed_from_row(conn, period)
        checks = reconcile(parsed, account_type)
        message = describe(checks)
        if period["reconcile_message"] != message:
            with conn:
                conn.execute(
                    "UPDATE statement_periods SET reconcile_message = ?, reconciled = ? "
                    "WHERE id = ?",
                    (message, int(is_reconciled(checks)), period["id"]),
                )
        if not is_reconciled(checks):
            messages.append(message)

    preserved = [
        segment
        for segment in stored.split("; ")
        if segment.startswith("Cheque ") or "cheque(s) could not be read" in segment
    ]
    combined = messages + preserved
    return "; ".join(combined) if combined else None


def _parsed_from_row(conn: sqlite3.Connection, period: sqlite3.Row) -> ParsedStatement:
    def _to_date(value):
        return date.fromisoformat(value) if value else None

    txns = conn.execute(
        "SELECT txn_date, direction, amount_cents FROM transactions WHERE period_id = ? ORDER BY id",
        (period["id"],),
    ).fetchall()
    return ParsedStatement(
        source=period["source"],
        period_start=_to_date(period["period_start"]),
        period_end=_to_date(period["period_end"]),
        opening_cents=period["opening_cents"],
        closing_cents=period["closing_cents"],
        debit_count=period["debit_count"],
        debit_total_cents=period["debit_total_cents"],
        credit_count=period["credit_count"],
        credit_total_cents=period["credit_total_cents"],
        transactions=[
            ParsedTransaction(
                printed_date=t["txn_date"],
                description="",
                direction=t["direction"],
                amount_cents=t["amount_cents"],
                txn_date=_to_date(t["txn_date"]),
            )
            for t in txns
        ],
    )


def _account_type(conn: sqlite3.Connection, statement_id: int) -> str:
    row = conn.execute(
        "SELECT a.account_type FROM statements s JOIN accounts a ON a.id = s.account_id WHERE s.id = ?",
        (statement_id,),
    ).fetchone()
    return row["account_type"]


def mark_statement_failed(conn: sqlite3.Connection, statement_id: int, message: str) -> None:
    with conn:
        conn.execute(
            "UPDATE statements SET status = ?, error = ?, updated_at = datetime('now') WHERE id = ?",
            (STATUS_FAILED, message, statement_id),
        )


def _set_status(conn: sqlite3.Connection, statement_id: int, status: str) -> None:
    with conn:
        conn.execute(
            "UPDATE statements SET status = ?, error = NULL, updated_at = datetime('now') "
            "WHERE id = ?",
            (status, statement_id),
        )


def _is_active_account(conn: sqlite3.Connection, client_id: int, account_id: int) -> bool:
    row = conn.execute(
        "SELECT archived FROM accounts WHERE id = ? AND client_id = ?",
        (account_id, client_id),
    ).fetchone()
    return row is not None and not row["archived"]


def _display_name(filename: str) -> str:
    name = _CONTROL_CHARACTERS.sub("", os.path.basename(filename or "")).strip()
    return name[:MAX_NAME_LENGTH] or "upload"


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
