from __future__ import annotations

import csv
import io
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from ibk.services.clients import NotFoundError, ValidationError
from ibk.services.statements import STATUS_EXPORTED, get_statement

COLUMNS = [
    "Date",
    "Type",
    "Vendor",
    "Exp Acc",
    "Customer",
    "Payment Method",
    "Deposit Type",
    "From Account",
    "Acc Type",
    "Amount",
    "Subtotal",
    "HST/GST",
    "PST",
    "Currency",
    "Notes",
]

_EXPORTABLE = ("extracted", "needs_review", "exported")
_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class ExportRecord:
    id: int
    client_id: int
    statement_id: int
    filename: str
    stored_path: str
    row_count: int
    excluded_count: int
    created_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ExportRecord:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            statement_id=row["statement_id"],
            filename=row["filename"],
            stored_path=row["stored_path"],
            row_count=row["row_count"],
            excluded_count=row["excluded_count"],
            created_at=row["created_at"],
        )


def export_amount_cents(account_type: str, direction: str, amount_cents: int) -> int:
    """Statement-signed amounts for every type: bank debits negative, bank
    credits positive; credit purchases positive, credit credits negative."""
    if account_type == "Credit":
        return amount_cents if direction == "debit" else -amount_cents
    return -amount_cents if direction == "debit" else amount_cents


def format_date(value: date, date_format: str) -> str:
    if date_format == "DD-MM-YYYY":
        return value.strftime("%d-%m-%Y")
    return value.isoformat()


def format_amount(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def split_tax_amounts(
    amount_cents: int, hst_gst_rate_e4: int | None, pst_rate_e4: int | None
) -> tuple[int, int, int]:
    """Penny-exact (subtotal, HST/GST, PST) in cents, signed like the amount.

    subtotal = total / (1 + hst + pst); taxes are the remainder. With both
    taxes, HST/GST is rounded half-up and PST takes the rest, so the three
    parts always sum exactly to the statement amount.
    """
    sign = -1 if amount_cents < 0 else 1
    total = abs(amount_cents)
    hst = Decimal(hst_gst_rate_e4 or 0) / Decimal(1_000_000)
    pst = Decimal(pst_rate_e4 or 0) / Decimal(1_000_000)
    subtotal = int(
        (Decimal(total) / (Decimal(1) + hst + pst)).quantize(
            Decimal("1"), rounding=ROUND_HALF_UP
        )
    )
    tax_total = total - subtotal
    if hst == 0 and pst == 0:
        hst_amount, pst_amount = 0, 0
    elif pst == 0:
        hst_amount, pst_amount = tax_total, 0
    elif hst == 0:
        hst_amount, pst_amount = 0, tax_total
    else:
        hst_amount = int(
            (Decimal(tax_total) * hst / (hst + pst)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        pst_amount = tax_total - hst_amount
    return sign * subtotal, sign * hst_amount, sign * pst_amount


def build_notes(row: sqlite3.Row) -> str:
    parts: list[str] = []
    if row["cheque_no"]:
        parts.append(f"Cheque {row['cheque_no']}")
    if row["payee"] and row["payee"] != row["description"]:
        parts.append(f"Payee: {row['payee']}")
    if row["memo"]:
        parts.append(row["memo"])
    if row["reference"]:
        parts.append(row["reference"])
    return "; ".join(parts)


def create_export(
    conn: sqlite3.Connection,
    upload_dir: Path,
    client_id: int,
    statement_id: int,
    date_format: str,
) -> ExportRecord:
    statement = get_statement(conn, client_id, statement_id)
    if statement.status not in _EXPORTABLE:
        raise ValidationError("This statement cannot be exported yet.")

    account = conn.execute(
        "SELECT account_type, currency FROM accounts WHERE id = ?", (statement.account_id,)
    ).fetchone()
    rows = conn.execute(
        "SELECT t.txn_date, t.description, t.direction, t.amount_cents, t.txn_type, t.cheque_no, "
        "t.reference, t.payee, t.memo, v.name AS vendor_name, e.name AS expense_name, "
        "c.name AS customer_name, pm.name AS payment_method_name, dt.name AS deposit_type_name, "
        "fa.name AS from_account_name, fa.last4 AS from_account_last4, "
        "ht.rate_e4 AS hst_gst_rate_e4, pt.rate_e4 AS pst_rate_e4 "
        "FROM transactions t "
        "LEFT JOIN vendors v ON v.id = t.vendor_id "
        "LEFT JOIN expense_accounts e ON e.id = t.expense_account_id "
        "LEFT JOIN customers c ON c.id = t.customer_id "
        "LEFT JOIN payment_methods pm ON pm.id = t.payment_method_id "
        "LEFT JOIN deposit_types dt ON dt.id = t.deposit_type_id "
        "LEFT JOIN accounts fa ON fa.id = t.from_account_id "
        "LEFT JOIN taxes ht ON ht.id = t.hst_gst_tax_id "
        "LEFT JOIN taxes pt ON pt.id = t.pst_tax_id "
        "WHERE t.statement_id = ? ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()

    included = list(rows)
    excluded_count = 0

    if not included:
        raise ValidationError("This statement has no transactions to export.")

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in included:
        amount_cents = export_amount_cents(
            account["account_type"], row["direction"], row["amount_cents"]
        )
        if row["txn_type"] == "payment":
            subtotal_cents, hst_cents, pst_cents = split_tax_amounts(amount_cents, None, None)
        else:
            subtotal_cents, hst_cents, pst_cents = split_tax_amounts(
                amount_cents, row["hst_gst_rate_e4"], row["pst_rate_e4"]
            )
        from_account = ""
        if row["from_account_name"]:
            from_account = row["from_account_name"]
            if row["from_account_last4"]:
                from_account += f" ({row['from_account_last4']})"
        writer.writerow(
            [
                format_date(date.fromisoformat(row["txn_date"]), date_format),
                row["txn_type"].capitalize(),
                row["vendor_name"] or "",
                row["expense_name"] or "",
                row["customer_name"] or "",
                row["payment_method_name"] or "",
                row["deposit_type_name"] or "",
                from_account,
                account["account_type"],
                format_amount(amount_cents),
                format_amount(subtotal_cents),
                format_amount(hst_cents),
                format_amount(pst_cents),
                account["currency"],
                build_notes(row),
            ]
        )

    export_dir = upload_dir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    stored_path = f"{client_id}/{uuid.uuid4().hex}.csv"
    final = export_dir / stored_path
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_text(buffer.getvalue(), encoding="utf-8")

    stem = _FILENAME_SAFE.sub("-", Path(statement.original_filename).stem).strip("-") or "statement"
    filename = f"{stem}-export.csv"
    try:
        with conn:
            cursor = conn.execute(
                "INSERT INTO exports (client_id, statement_id, filename, stored_path, "
                "row_count, excluded_count) VALUES (?, ?, ?, ?, ?, ?)",
                (client_id, statement_id, filename, stored_path, len(included), excluded_count),
            )
            export_id = cursor.lastrowid
            filename = f"{stem}-export-{export_id}.csv"
            conn.execute("UPDATE exports SET filename = ? WHERE id = ?", (filename, export_id))
            conn.execute(
                "UPDATE statements SET status = ?, updated_at = datetime('now') WHERE id = ?",
                (STATUS_EXPORTED, statement_id),
            )
    except BaseException:
        final.unlink(missing_ok=True)
        raise

    return get_export(conn, client_id, export_id)


def list_exports(conn: sqlite3.Connection, client_id: int, statement_id: int) -> list[ExportRecord]:
    get_statement(conn, client_id, statement_id)
    rows = conn.execute(
        "SELECT * FROM exports WHERE client_id = ? AND statement_id = ? ORDER BY id DESC",
        (client_id, statement_id),
    ).fetchall()
    return [ExportRecord.from_row(row) for row in rows]


def get_export(conn: sqlite3.Connection, client_id: int, export_id: int) -> ExportRecord:
    row = conn.execute(
        "SELECT * FROM exports WHERE id = ? AND client_id = ?",
        (export_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Export not found.")
    return ExportRecord.from_row(row)


def export_path(upload_dir: Path, record: ExportRecord) -> Path:
    base = (upload_dir / "exports").resolve()
    path = (base / record.stored_path).resolve()
    if base not in path.parents:
        raise NotFoundError("Export file not found.")
    return path
