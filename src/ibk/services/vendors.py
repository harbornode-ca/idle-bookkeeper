from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ibk.services.clients import NotFoundError, ValidationError, clean_name, get_client

ALIAS_MAX_LENGTH = 100

_VENDOR_SELECT = (
    "SELECT v.id, v.client_id, v.name, v.default_expense_account_id, "
    "e.name AS default_expense_account_name, v.archived "
    "FROM vendors v LEFT JOIN expense_accounts e ON e.id = v.default_expense_account_id"
)


@dataclass(frozen=True)
class Vendor:
    id: int
    client_id: int
    name: str
    default_expense_account_id: int | None
    default_expense_account_name: str | None
    archived: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Vendor:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            name=row["name"],
            default_expense_account_id=row["default_expense_account_id"],
            default_expense_account_name=row["default_expense_account_name"],
            archived=bool(row["archived"]),
        )


@dataclass(frozen=True)
class VendorAlias:
    id: int
    vendor_id: int
    alias: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> VendorAlias:
        return cls(id=row["id"], vendor_id=row["vendor_id"], alias=row["alias"])


def list_vendors(
    conn: sqlite3.Connection, client_id: int, include_archived: bool = False
) -> list[Vendor]:
    get_client(conn, client_id)
    sql = _VENDOR_SELECT + " WHERE v.client_id = ?"
    if not include_archived:
        sql += " AND v.archived = 0"
    sql += " ORDER BY v.name COLLATE NOCASE"
    return [Vendor.from_row(row) for row in conn.execute(sql, (client_id,))]


def get_vendor(conn: sqlite3.Connection, client_id: int, vendor_id: int) -> Vendor:
    row = conn.execute(
        _VENDOR_SELECT + " WHERE v.id = ? AND v.client_id = ?",
        (vendor_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Vendor not found.")
    return Vendor.from_row(row)


def create_vendor(
    conn: sqlite3.Connection,
    client_id: int,
    name: str,
    default_expense_account_id: int | None = None,
) -> int:
    get_client(conn, client_id)
    name = clean_name(name, "Vendor name")
    _check_vendor_name(conn, client_id, name)
    default_id = _check_expense_account(conn, client_id, default_expense_account_id)

    with conn:
        cursor = conn.execute(
            "INSERT INTO vendors (client_id, name, default_expense_account_id) VALUES (?, ?, ?)",
            (client_id, name, default_id),
        )
    return cursor.lastrowid


def update_vendor(
    conn: sqlite3.Connection,
    client_id: int,
    vendor_id: int,
    name: str,
    default_expense_account_id: int | None,
) -> None:
    current = get_vendor(conn, client_id, vendor_id)
    name = clean_name(name, "Vendor name")
    _check_vendor_name(conn, client_id, name, exclude_id=vendor_id)
    default_id = _check_expense_account(
        conn,
        client_id,
        default_expense_account_id,
        current_id=current.default_expense_account_id,
    )

    with conn:
        conn.execute(
            "UPDATE vendors SET name = ?, default_expense_account_id = ? "
            "WHERE id = ? AND client_id = ?",
            (name, default_id, vendor_id, client_id),
        )


def set_vendor_archived(
    conn: sqlite3.Connection, client_id: int, vendor_id: int, archived: bool
) -> None:
    vendor = get_vendor(conn, client_id, vendor_id)
    if not archived:
        _check_vendor_name(conn, client_id, vendor.name, exclude_id=vendor_id)

    with conn:
        conn.execute(
            "UPDATE vendors SET archived = ? WHERE id = ? AND client_id = ?",
            (int(archived), vendor_id, client_id),
        )


def list_aliases(conn: sqlite3.Connection, client_id: int, vendor_id: int) -> list[VendorAlias]:
    get_vendor(conn, client_id, vendor_id)
    rows = conn.execute(
        "SELECT id, vendor_id, alias FROM vendor_aliases "
        "WHERE vendor_id = ? AND client_id = ? ORDER BY alias",
        (vendor_id, client_id),
    )
    return [VendorAlias.from_row(row) for row in rows]


def add_alias(conn: sqlite3.Connection, client_id: int, vendor_id: int, alias: str) -> int:
    get_vendor(conn, client_id, vendor_id)
    alias = normalize_alias(alias)

    owner = conn.execute(
        "SELECT v.name FROM vendor_aliases a JOIN vendors v ON v.id = a.vendor_id "
        "WHERE a.client_id = ? AND a.alias = ?",
        (client_id, alias),
    ).fetchone()
    if owner is not None:
        raise ValidationError(f"The alias '{alias}' is already used by vendor '{owner['name']}'.")

    with conn:
        cursor = conn.execute(
            "INSERT INTO vendor_aliases (vendor_id, client_id, alias) VALUES (?, ?, ?)",
            (vendor_id, client_id, alias),
        )
    return cursor.lastrowid


def remove_alias(conn: sqlite3.Connection, client_id: int, vendor_id: int, alias_id: int) -> None:
    get_vendor(conn, client_id, vendor_id)
    with conn:
        cursor = conn.execute(
            "DELETE FROM vendor_aliases WHERE id = ? AND vendor_id = ? AND client_id = ?",
            (alias_id, vendor_id, client_id),
        )
    if cursor.rowcount == 0:
        raise NotFoundError("Alias not found.")


def normalize_alias(value: str) -> str:
    alias = " ".join(value.split()).upper()
    if not alias:
        raise ValidationError("Alias is required.")
    if len(alias) > ALIAS_MAX_LENGTH:
        raise ValidationError(f"Alias must be {ALIAS_MAX_LENGTH} characters or fewer.")
    return alias


def _check_vendor_name(
    conn: sqlite3.Connection, client_id: int, name: str, exclude_id: int | None = None
) -> None:
    row = conn.execute(
        "SELECT 1 FROM vendors WHERE client_id = ? AND name = ? COLLATE NOCASE "
        "AND archived = 0 AND id != ?",
        (client_id, name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row is not None:
        raise ValidationError(f"A vendor named '{name}' already exists.")


def _check_expense_account(
    conn: sqlite3.Connection,
    client_id: int,
    expense_account_id: int | None,
    current_id: int | None = None,
) -> int | None:
    if expense_account_id is None or expense_account_id == current_id:
        return expense_account_id

    row = conn.execute(
        "SELECT archived FROM expense_accounts WHERE id = ? AND client_id = ?",
        (expense_account_id, client_id),
    ).fetchone()
    if row is None or row["archived"]:
        raise ValidationError("Choose an active expense account for this client.")
    return expense_account_id
