from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass

from ibk.services.clients import NotFoundError, ValidationError, clean_name, get_client

_WHITESPACE = re.compile(r"\s+")


def normalize_text(value: str) -> str:
    return _WHITESPACE.sub(" ", (value or "")).strip().upper()

# kind -> (table, keyword table, item fk column, label singular, label for messages)
_LISTS = {
    "deposit_type": (
        "deposit_types",
        "deposit_type_keywords",
        "deposit_type_id",
        "Deposit type",
    ),
    "payment_method": (
        "payment_methods",
        "payment_method_keywords",
        "payment_method_id",
        "Payment method",
    ),
}
KEYWORD_MAX_LENGTH = 60


@dataclass(frozen=True)
class ListItem:
    id: int
    client_id: int
    kind: str
    name: str
    archived: bool

    @property
    def label(self) -> str:
        return _LISTS[self.kind][3]

    @classmethod
    def from_row(cls, row: sqlite3.Row, kind: str) -> ListItem:
        return cls(
            id=row["id"],
            client_id=row["client_id"],
            kind=kind,
            name=row["name"],
            archived=bool(row["archived"]),
        )


def _config(kind: str):
    try:
        return _LISTS[kind]
    except KeyError:
        raise ValidationError("Choose deposit types or payment methods.")


def list_items(
    conn: sqlite3.Connection,
    client_id: int,
    kind: str,
    include_archived: bool = False,
) -> list[ListItem]:
    get_client(conn, client_id)
    table, _, _, _ = _config(kind)
    sql = f"SELECT id, client_id, name, archived FROM {table} WHERE client_id = ?"
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY name COLLATE NOCASE"
    return [ListItem.from_row(row, kind) for row in conn.execute(sql, (client_id,))]


def get_item(conn: sqlite3.Connection, client_id: int, kind: str, item_id: int) -> ListItem:
    table, _, _, label = _config(kind)
    row = conn.execute(
        f"SELECT id, client_id, name, archived FROM {table} WHERE id = ? AND client_id = ?",
        (item_id, client_id),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"{label} not found.")
    return ListItem.from_row(row, kind)


def create_item(conn: sqlite3.Connection, client_id: int, kind: str, name: str) -> int:
    get_client(conn, client_id)
    _config(kind)
    name = clean_name(name, _LISTS[kind][3] + " name")
    _check_name(conn, client_id, kind, name)
    table = _LISTS[kind][0]
    with conn:
        cursor = conn.execute(
            f"INSERT INTO {table} (client_id, name) VALUES (?, ?)", (client_id, name)
        )
    return cursor.lastrowid


def update_item(
    conn: sqlite3.Connection, client_id: int, kind: str, item_id: int, name: str
) -> None:
    get_item(conn, client_id, kind, item_id)
    name = clean_name(name, _LISTS[kind][3] + " name")
    _check_name(conn, client_id, kind, name, exclude_id=item_id)
    table = _LISTS[kind][0]
    with conn:
        conn.execute(
            f"UPDATE {table} SET name = ? WHERE id = ? AND client_id = ?",
            (name, item_id, client_id),
        )


def set_item_archived(
    conn: sqlite3.Connection, client_id: int, kind: str, item_id: int, archived: bool
) -> None:
    item = get_item(conn, client_id, kind, item_id)
    if not archived:
        _check_name(conn, client_id, kind, item.name, exclude_id=item_id)
    table = _LISTS[kind][0]
    with conn:
        conn.execute(
            f"UPDATE {table} SET archived = ? WHERE id = ? AND client_id = ?",
            (int(archived), item_id, client_id),
        )


def list_item_keywords(
    conn: sqlite3.Connection, client_id: int, kind: str, item_id: int
) -> list[sqlite3.Row]:
    get_item(conn, client_id, kind, item_id)
    _, keyword_table, fk, _ = _config(kind)
    return conn.execute(
        f"SELECT id, {fk}, client_id, keyword FROM {keyword_table} "
        f"WHERE {fk} = ? AND client_id = ? ORDER BY keyword",
        (item_id, client_id),
    ).fetchall()


def add_item_keyword(
    conn: sqlite3.Connection, client_id: int, kind: str, item_id: int, keyword: str
) -> int:
    get_item(conn, client_id, kind, item_id)
    _, keyword_table, fk, _ = _config(kind)
    cleaned = normalize_text(keyword)
    if not cleaned:
        raise ValidationError("Keyword is required.")
    if len(cleaned) > KEYWORD_MAX_LENGTH:
        raise ValidationError(f"Keyword must be {KEYWORD_MAX_LENGTH} characters or fewer.")
    existing = conn.execute(
        f"SELECT 1 FROM {keyword_table} WHERE {fk} = ? AND keyword = ?", (item_id, cleaned)
    ).fetchone()
    if existing is not None:
        raise ValidationError(f"Keyword '{cleaned}' already exists for this item.")
    with conn:
        cursor = conn.execute(
            f"INSERT INTO {keyword_table} ({fk}, client_id, keyword) VALUES (?, ?, ?)",
            (item_id, client_id, cleaned),
        )
    return cursor.lastrowid


def remove_item_keyword(
    conn: sqlite3.Connection, client_id: int, kind: str, item_id: int, keyword_id: int
) -> None:
    get_item(conn, client_id, kind, item_id)
    _, keyword_table, fk, _ = _config(kind)
    with conn:
        cursor = conn.execute(
            f"DELETE FROM {keyword_table} WHERE {fk} = ? AND client_id = ? AND id = ?",
            (item_id, client_id, keyword_id),
        )
    if cursor.rowcount == 0:
        raise NotFoundError("Keyword not found.")


def keyword_items(conn: sqlite3.Connection, client_id: int, kind: str):
    """(item_id, keyword) pairs for active items, for auto-assignment rules."""
    table, keyword_table, fk, _ = _config(kind)
    return conn.execute(
        f"SELECT k.{fk} AS item_id, k.keyword FROM {keyword_table} k "
        f"JOIN {table} i ON i.id = k.{fk} "
        "WHERE i.client_id = ? AND i.archived = 0 AND k.client_id = ?",
        (client_id, client_id),
    ).fetchall()


def _check_name(conn, client_id, kind, name, exclude_id=None):
    table, _, _, label = _config(kind)
    row = conn.execute(
        f"SELECT 1 FROM {table} WHERE client_id = ? AND name = ? COLLATE NOCASE "
        "AND archived = 0 AND id != ?",
        (client_id, name, exclude_id if exclude_id is not None else -1),
    ).fetchone()
    if row is not None:
        raise ValidationError(f"A {label.lower()} named '{name}' already exists.")
