from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from ibk.services.t2125 import T2125_EXPENSE_ACCOUNTS

DATE_INPUT_FORMATS: dict[str, str] = {
    "auto": "Auto-detect",
    "DD/MM": "Day first (DD/MM)",
    "MM/DD": "Month first (MM/DD)",
}
ACCOUNT_TYPES: tuple[str, ...] = ("Bank", "Credit")
NAME_MAX_LENGTH = 120
DEFAULT_CURRENCY = "CAD"
DEFAULT_PAYMENT_METHODS: tuple[str, ...] = (
    "Cash",
    "Cheque",
    "E-Transfer",
    "Credit Card",
    "Direct Deposit",
    "Other",
)

_CURRENCY_PATTERN = re.compile(r"[A-Z]{3}")
_LAST4_PATTERN = re.compile(r"[0-9]{4}")

_LABELS = {
    "clients": "client",
    "accounts": "account",
    "expense_accounts": "expense account",
}
_SCOPED_TABLES = {"accounts", "expense_accounts"}


class ValidationError(ValueError):
    pass


class NotFoundError(LookupError):
    pass


@dataclass(frozen=True)
class Client:
    id: int
    name: str
    archived: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Client:
        return cls(id=row["id"], name=row["name"], archived=bool(row["archived"]))


@dataclass(frozen=True)
class Account:
    id: int
    client_id: int
    name: str
    account_type: str
    currency: str
    last4: str
    date_input_format: str
    archived: bool
    qb_payment_method: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Account:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            name=row["name"],
            account_type=row["account_type"],
            currency=row["currency"],
            last4=row["last4"],
            date_input_format=row["date_input_format"],
            archived=bool(row["archived"]),
            qb_payment_method=row["qb_payment_method"] or "",
        )


@dataclass(frozen=True)
class ExpenseAccount:
    id: int
    client_id: int
    name: str
    t2125_line: str | None
    archived: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> ExpenseAccount:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            name=row["name"],
            t2125_line=row["t2125_line"],
            archived=bool(row["archived"]),
        )


def list_clients(conn: sqlite3.Connection, include_archived: bool = False) -> list[Client]:
    sql = "SELECT id, name, archived FROM clients"
    if not include_archived:
        sql += " WHERE archived = 0"
    sql += " ORDER BY name COLLATE NOCASE"
    return [Client.from_row(row) for row in conn.execute(sql)]


def get_client(conn: sqlite3.Connection, client_id: int) -> Client:
    row = conn.execute(
        "SELECT id, name, archived FROM clients WHERE id = ?",
        (client_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError("Client not found.")
    return Client.from_row(row)


def create_client(conn: sqlite3.Connection, name: str) -> int:
    name = clean_name(name, "Client name")
    _check_unique(conn, "clients", name)

    with conn:
        cursor = conn.execute("INSERT INTO clients (name) VALUES (?)", (name,))
        client_id = cursor.lastrowid
        conn.executemany(
            "INSERT INTO expense_accounts (client_id, name, t2125_line) VALUES (?, ?, ?)",
            [(client_id, account_name, line) for account_name, line in T2125_EXPENSE_ACCOUNTS],
        )
        conn.executemany(
            "INSERT INTO payment_methods (client_id, name) VALUES (?, ?)",
            [(client_id, name) for name in DEFAULT_PAYMENT_METHODS],
        )
    return client_id


def rename_client(conn: sqlite3.Connection, client_id: int, name: str) -> None:
    get_client(conn, client_id)
    name = clean_name(name, "Client name")
    _check_unique(conn, "clients", name, exclude_id=client_id)

    with conn:
        conn.execute("UPDATE clients SET name = ? WHERE id = ?", (name, client_id))


def set_client_archived(conn: sqlite3.Connection, client_id: int, archived: bool) -> None:
    _set_archived(conn, "clients", client_id, None, archived)


def list_accounts(
    conn: sqlite3.Connection, client_id: int, include_archived: bool = False
) -> list[Account]:
    sql = (
        "SELECT id, client_id, name, account_type, currency, last4, date_input_format, archived, "
        "qb_payment_method FROM accounts WHERE client_id = ?"
    )
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY name COLLATE NOCASE"
    return [Account.from_row(row) for row in conn.execute(sql, (client_id,))]


def create_account(
    conn: sqlite3.Connection,
    client_id: int,
    name: str,
    account_type: str,
    currency: str,
    last4: str,
    date_input_format: str = "auto",
) -> int:
    get_client(conn, client_id)
    name, account_type, currency, last4, date_input_format = _clean_account_fields(
        name, account_type, currency, last4, date_input_format
    )
    _check_unique(conn, "accounts", name, client_id=client_id)

    with conn:
        cursor = conn.execute(
            "INSERT INTO accounts "
            "(client_id, name, account_type, currency, last4, date_input_format) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (client_id, name, account_type, currency, last4, date_input_format),
        )
    return cursor.lastrowid


def update_account(
    conn: sqlite3.Connection,
    client_id: int,
    account_id: int,
    name: str,
    account_type: str,
    currency: str,
    last4: str,
    date_input_format: str = "auto",
    qb_payment_method: str | None = None,
) -> None:
    _require(conn, "accounts", account_id, client_id)
    name, account_type, currency, last4, date_input_format = _clean_account_fields(
        name, account_type, currency, last4, date_input_format
    )
    _check_unique(conn, "accounts", name, client_id=client_id, exclude_id=account_id)
    if qb_payment_method is None:
        qb_payment_method = conn.execute(
            "SELECT qb_payment_method FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()["qb_payment_method"] or ""

    with conn:
        conn.execute(
            "UPDATE accounts SET name = ?, account_type = ?, currency = ?, last4 = ?, "
            "date_input_format = ?, qb_payment_method = ? WHERE id = ? AND client_id = ?",
            (name, account_type, currency, last4, date_input_format,
             qb_payment_method.strip(), account_id, client_id),
        )


def set_account_archived(
    conn: sqlite3.Connection, client_id: int, account_id: int, archived: bool
) -> None:
    _set_archived(conn, "accounts", account_id, client_id, archived)


def list_expense_accounts(
    conn: sqlite3.Connection, client_id: int, include_archived: bool = False
) -> list[ExpenseAccount]:
    sql = (
        "SELECT id, client_id, name, t2125_line, archived "
        "FROM expense_accounts WHERE client_id = ?"
    )
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY name COLLATE NOCASE"
    return [ExpenseAccount.from_row(row) for row in conn.execute(sql, (client_id,))]


def create_expense_account(conn: sqlite3.Connection, client_id: int, name: str) -> int:
    get_client(conn, client_id)
    name = clean_name(name, "Expense account name")
    _check_unique(conn, "expense_accounts", name, client_id=client_id)

    with conn:
        cursor = conn.execute(
            "INSERT INTO expense_accounts (client_id, name) VALUES (?, ?)",
            (client_id, name),
        )
    return cursor.lastrowid


def update_expense_account(
    conn: sqlite3.Connection, client_id: int, expense_account_id: int, name: str
) -> None:
    _require(conn, "expense_accounts", expense_account_id, client_id)
    name = clean_name(name, "Expense account name")
    _check_unique(
        conn,
        "expense_accounts",
        name,
        client_id=client_id,
        exclude_id=expense_account_id,
    )

    with conn:
        conn.execute(
            "UPDATE expense_accounts SET name = ? WHERE id = ? AND client_id = ?",
            (name, expense_account_id, client_id),
        )


def set_expense_account_archived(
    conn: sqlite3.Connection, client_id: int, expense_account_id: int, archived: bool
) -> None:
    _set_archived(conn, "expense_accounts", expense_account_id, client_id, archived)


_COUNTABLE_TABLES = {
    "clients",
    "accounts",
    "expense_accounts",
    "vendors",
    "customers",
    "payment_methods",
}


def count_archived(conn: sqlite3.Connection, table: str, client_id: int | None = None) -> int:
    if table not in _COUNTABLE_TABLES:
        raise ValueError(f"Cannot count archived rows in {table}")
    if table == "clients":
        row = conn.execute("SELECT COUNT(*) FROM clients WHERE archived = 1").fetchone()
    else:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE client_id = ? AND archived = 1", (client_id,)
        ).fetchone()
    return row[0]


def clean_name(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise ValidationError(f"{label} is required.")
    if len(value) > NAME_MAX_LENGTH:
        raise ValidationError(f"{label} must be {NAME_MAX_LENGTH} characters or fewer.")
    return value


def _clean_date_input_format(value: str) -> str:
    if value not in DATE_INPUT_FORMATS:
        raise ValidationError("Choose a valid date input format.")
    return value


def _clean_account_fields(
    name: str, account_type: str, currency: str, last4: str, date_input_format: str
) -> tuple[str, str, str, str, str]:
    name = clean_name(name, "Account name")
    if account_type not in ACCOUNT_TYPES:
        raise ValidationError("Account type must be Bank or Credit.")

    currency = currency.strip().upper() or DEFAULT_CURRENCY
    if not _CURRENCY_PATTERN.fullmatch(currency):
        raise ValidationError("Currency must be a three-letter code, for example CAD.")

    last4 = last4.strip()
    if not _LAST4_PATTERN.fullmatch(last4):
        raise ValidationError("Last 4 digits must be exactly four digits.")

    date_input_format = _clean_date_input_format(date_input_format)
    return name, account_type, currency, last4, date_input_format


def _check_unique(
    conn: sqlite3.Connection,
    table: str,
    name: str,
    client_id: int | None = None,
    exclude_id: int | None = None,
) -> None:
    clauses = ["name = ? COLLATE NOCASE", "archived = 0", "id != ?"]
    params: list[Any] = [name, exclude_id if exclude_id is not None else -1]
    if table in _SCOPED_TABLES:
        clauses.insert(0, "client_id = ?")
        params.insert(0, client_id)

    row = conn.execute(
        f"SELECT 1 FROM {table} WHERE {' AND '.join(clauses)}", params
    ).fetchone()
    if row is not None:
        raise ValidationError(
            f"A {_LABELS[table]} named '{name}' already exists."
        )


def _require(
    conn: sqlite3.Connection, table: str, row_id: int, client_id: int | None
) -> sqlite3.Row:
    sql = f"SELECT * FROM {table} WHERE id = ?"
    params: list[Any] = [row_id]
    if table in _SCOPED_TABLES:
        sql += " AND client_id = ?"
        params.append(client_id)

    row = conn.execute(sql, params).fetchone()
    if row is None:
        raise NotFoundError(f"{_LABELS[table].capitalize()} not found.")
    return row


def _set_archived(
    conn: sqlite3.Connection,
    table: str,
    row_id: int,
    client_id: int | None,
    archived: bool,
) -> None:
    row = _require(conn, table, row_id, client_id)
    if not archived:
        scoped_client = row["client_id"] if table in _SCOPED_TABLES else None
        _check_unique(conn, table, row["name"], client_id=scoped_client, exclude_id=row_id)

    with conn:
        conn.execute(f"UPDATE {table} SET archived = ? WHERE id = ?", (int(archived), row_id))
