from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ibk.services.clients import NotFoundError, ValidationError, get_client

CHUNK_SIZE = 1024 * 1024
MAX_NAME_LENGTH = 200
JOB_PROCESS_STATEMENT = "process_statement"

STATUS_UPLOADED = "uploaded"
STATUS_PROCESSING = "processing"
STATUS_READY = "ready_for_extraction"
STATUS_FAILED = "failed"
STATUS_EXPORTED = "exported"

STATUS_LABELS: dict[str, str] = {
    STATUS_UPLOADED: "Uploaded, queued",
    STATUS_PROCESSING: "Processing",
    STATUS_READY: "Ready for extraction",
    STATUS_FAILED: "Failed",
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
        )


_STATEMENT_SELECT = (
    "SELECT s.id, s.client_id, s.account_id, a.name AS account_name, s.original_filename, "
    "s.size_bytes, s.status, s.error, s.created_at, s.stored_path, s.sha256 "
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


def process_statement(conn: sqlite3.Connection, upload_dir: Path, statement_id: int) -> None:
    row = conn.execute(
        "SELECT stored_path, sha256 FROM statements WHERE id = ?", (statement_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("Statement not found.")

    _set_status(conn, statement_id, STATUS_PROCESSING)

    path = upload_dir / row["stored_path"]
    if not path.is_file() or _sha256_of(path) != row["sha256"]:
        raise RuntimeError("The stored file is missing or has changed.")

    _set_status(conn, statement_id, STATUS_READY)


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
