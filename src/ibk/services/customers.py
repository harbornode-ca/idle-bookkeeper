from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ibk.services.clients import NotFoundError, ValidationError, clean_name, get_client
from ibk.services.vendors import normalize_alias


@dataclass(frozen=True)
class Customer:
    id: int
    client_id: int
    name: str
    archived: bool

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Customer:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            name=row["name"],
            archived=bool(row["archived"]),
        )


@dataclass(frozen=True)
class CustomerAlias:
    id: int
    customer_id: int
    alias: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> CustomerAlias:
        return cls(id=row["id"], customer_id=row["customer_id"], alias=row["alias"])


def list_customers(
    conn: sqlite3.Connection, client_id: int, include_archived: bool = False
) -> list[Customer]:
    get_client(conn, client_id)
    sql = "SELECT id, client_id, name, archived FROM customers WHERE client_id = ?"
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY name COLLATE NOCASE"
    return [Customer.from_row(row) for row in conn.execute(sql, (client_id,))]


def get_customer(conn: sqlite3.Connection, client_id: int, customer_id: int) -> Customer:
    row = conn.execute(
        "SELECT id, client_id, name, archived FROM customers WHERE id = ? AND client_id = ?",
        (customer_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Customer not found.")
    return Customer.from_row(row)


def create_customer(conn: sqlite3.Connection, client_id: int, name: str) -> int:
    get_client(conn, client_id)
    name = clean_name(name, "Customer name")
    _check_customer_name(conn, client_id, name)
    with conn:
        cursor = conn.execute(
            "INSERT INTO customers (client_id, name) VALUES (?, ?)", (client_id, name)
        )
    return cursor.lastrowid


def update_customer(conn: sqlite3.Connection, client_id: int, customer_id: int, name: str) -> None:
    get_customer(conn, client_id, customer_id)
    name = clean_name(name, "Customer name")
    _check_customer_name(conn, client_id, name, exclude_id=customer_id)
    with conn:
        conn.execute(
            "UPDATE customers SET name = ? WHERE id = ? AND client_id = ?",
            (name, customer_id, client_id),
        )


def set_customer_archived(
    conn: sqlite3.Connection, client_id: int, customer_id: int, archived: bool
) -> None:
    customer = get_customer(conn, client_id, customer_id)
    if not archived:
        _check_customer_name(conn, client_id, customer.name, exclude_id=customer_id)
    with conn:
        conn.execute(
            "UPDATE customers SET archived = ? WHERE id = ? AND client_id = ?",
            (int(archived), customer_id, client_id),
        )


def list_aliases(
    conn: sqlite3.Connection, client_id: int, customer_id: int
) -> list[CustomerAlias]:
    get_customer(conn, client_id, customer_id)
    rows = conn.execute(
        "SELECT id, customer_id, alias FROM customer_aliases "
        "WHERE customer_id = ? AND client_id = ? ORDER BY alias",
        (customer_id, client_id),
    ).fetchall()
    return [CustomerAlias.from_row(row) for row in rows]


def add_alias(conn: sqlite3.Connection, client_id: int, customer_id: int, alias: str) -> int:
    get_customer(conn, client_id, customer_id)
    alias = normalize_alias(alias)
    owner = conn.execute(
        "SELECT c.name FROM customer_aliases a JOIN customers c ON c.id = a.customer_id "
        "WHERE a.client_id = ? AND a.alias = ?",
        (client_id, alias),
    ).fetchone()
    if owner is not None:
        raise ValidationError(
            f"The alias '{alias}' is already used by customer '{owner['name']}'."
        )
    with conn:
        cursor = conn.execute(
            "INSERT INTO customer_aliases (customer_id, client_id, alias) VALUES (?, ?, ?)",
            (customer_id, client_id, alias),
        )
    return cursor.lastrowid


def remove_alias(
    conn: sqlite3.Connection, client_id: int, customer_id: int, alias_id: int
) -> None:
    get_customer(conn, client_id, customer_id)
    with conn:
        cursor = conn.execute(
            "DELETE FROM customer_aliases WHERE customer_id = ? AND client_id = ? AND id = ?",
            (customer_id, client_id, alias_id),
        )
    if cursor.rowcount == 0:
        raise NotFoundError("Alias not found.")


def _check_customer_name(
    conn: sqlite3.Connection,
    client_id: int,
    name: str,
    exclude_id: int | None = None,
) -> None:
    row = conn.execute(
        "SELECT 1 FROM customers WHERE client_id = ? AND name = ? COLLATE NOCASE "
        "AND archived = 0 AND id != ?",
        (client_id, name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row is not None:
        raise ValidationError(f"A customer named '{name}' already exists.")
