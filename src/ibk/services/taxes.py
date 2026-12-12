from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from ibk.services.clients import NotFoundError, ValidationError, clean_name, get_client

TAX_KINDS = ("hst_gst", "pst")
KIND_LABELS = {"hst_gst": "HST/GST", "pst": "PST"}


@dataclass(frozen=True)
class Tax:
    id: int
    client_id: int
    kind: str
    name: str
    rate_e4: int
    archived: bool

    @property
    def rate_percent(self) -> str:
        return format_rate(self.rate_e4)

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Tax:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            kind=row["kind"],
            name=row["name"],
            rate_e4=row["rate_e4"],
            archived=bool(row["archived"]),
        )


def format_rate(rate_e4: int) -> str:
    percent = (Decimal(rate_e4) / Decimal(10000)).normalize()
    return format(percent, "f")


def parse_rate_percent(value: str) -> int:
    text = (value or "").strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    if not text:
        raise ValidationError("Rate percent is required.")
    try:
        percent = Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise ValidationError("Rate percent must be a number, for example 13 or 9.975.")
    if percent <= 0 or percent >= 100:
        raise ValidationError("Rate percent must be greater than 0 and less than 100.")
    scaled = percent * 10000
    if scaled != scaled.to_integral_value():
        raise ValidationError("Rate percent may have at most four decimal places.")
    return int(scaled)


def clean_kind(kind: str) -> str:
    if kind not in TAX_KINDS:
        raise ValidationError("Choose HST/GST or PST.")
    return kind


def list_taxes(
    conn: sqlite3.Connection,
    client_id: int,
    kind: str | None = None,
    include_archived: bool = False,
) -> list[Tax]:
    get_client(conn, client_id)
    sql = "SELECT id, client_id, kind, name, rate_e4, archived FROM taxes WHERE client_id = ?"
    params: list[object] = [client_id]
    if kind is not None:
        sql += " AND kind = ?"
        params.append(clean_kind(kind))
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY kind, name COLLATE NOCASE"
    return [Tax.from_row(row) for row in conn.execute(sql, params)]


def get_tax(conn: sqlite3.Connection, client_id: int, tax_id: int) -> Tax:
    row = conn.execute(
        "SELECT id, client_id, kind, name, rate_e4, archived FROM taxes "
        "WHERE id = ? AND client_id = ?",
        (tax_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Tax not found.")
    return Tax.from_row(row)


def create_tax(
    conn: sqlite3.Connection, client_id: int, kind: str, name: str, rate_percent: str
) -> int:
    get_client(conn, client_id)
    kind = clean_kind(kind)
    name = clean_name(name, "Tax name")
    rate_e4 = parse_rate_percent(rate_percent)
    _check_tax_name(conn, client_id, kind, name)
    with conn:
        cursor = conn.execute(
            "INSERT INTO taxes (client_id, kind, name, rate_e4) VALUES (?, ?, ?, ?)",
            (client_id, kind, name, rate_e4),
        )
    return cursor.lastrowid


def update_tax(
    conn: sqlite3.Connection,
    client_id: int,
    tax_id: int,
    name: str,
    rate_percent: str,
) -> None:
    get_tax(conn, client_id, tax_id)
    name = clean_name(name, "Tax name")
    rate_e4 = parse_rate_percent(rate_percent)
    row = conn.execute("SELECT kind FROM taxes WHERE id = ?", (tax_id,)).fetchone()
    _check_tax_name(conn, client_id, row["kind"], name, exclude_id=tax_id)
    with conn:
        conn.execute(
            "UPDATE taxes SET name = ?, rate_e4 = ? WHERE id = ? AND client_id = ?",
            (name, rate_e4, tax_id, client_id),
        )


def set_tax_archived(
    conn: sqlite3.Connection, client_id: int, tax_id: int, archived: bool
) -> None:
    tax = get_tax(conn, client_id, tax_id)
    if not archived:
        _check_tax_name(conn, client_id, tax.kind, tax.name, exclude_id=tax_id)
    with conn:
        conn.execute(
            "UPDATE taxes SET archived = ? WHERE id = ? AND client_id = ?",
            (int(archived), tax_id, client_id),
        )


def _check_tax_name(
    conn: sqlite3.Connection,
    client_id: int,
    kind: str,
    name: str,
    exclude_id: int | None = None,
) -> None:
    row = conn.execute(
        "SELECT 1 FROM taxes WHERE client_id = ? AND kind = ? AND name = ? COLLATE NOCASE "
        "AND archived = 0 AND id != ?",
        (client_id, kind, name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row is not None:
        label = KIND_LABELS[kind]
        raise ValidationError(f"A {label} tax named '{name}' already exists.")
