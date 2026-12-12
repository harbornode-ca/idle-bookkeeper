from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

from ibk.config import Config
from ibk.services import customers as customers_service
from ibk.services import taxes as taxes_service
from ibk.services import transaction_lists as lists_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import NotFoundError, ValidationError, get_client
from ibk.services.embeddings import EmbeddingClient, best_match, pack_vector, unpack_vector
from ibk.services.statements import get_statement

Matcher = Callable[[sqlite3.Connection, int], None]

VENDOR_GUESS_FLOOR = 0.65
VENDOR_CONFIDENT = 0.82
EXPENSE_GUESS_FLOOR = 0.65
EXPENSE_CONFIDENT = 0.75
CUSTOMER_GUESS_FLOOR = 0.65
CUSTOMER_CONFIDENT = 0.82
PAYMENT_METHOD_GUESS_FLOOR = 0.65
PAYMENT_METHOD_CONFIDENT = 0.75
TYPE_GUESS_FLOOR = 0.65
TYPE_CONFIDENT = 0.82
HISTORY_REFERENCE_LIMIT = 10

TXN_TYPES = ("expense", "deposit", "receivable", "payment")
TXN_TYPE_LABELS = {
    "expense": "Expense",
    "deposit": "Deposit",
    "receivable": "Receivable",
    "payment": "Payment",
}

_WHITESPACE = re.compile(r"\s+")

REFUND_KEYWORDS = ("REFUND", "RETURN", "REIMBURS", "REVERSAL")


def make_matcher(config: Config) -> Matcher:
    embedder = None
    if config.api_key and config.embedding_model:
        embedder = EmbeddingClient(config.api_endpoint, config.api_key, config.embedding_model)

    def run(conn: sqlite3.Connection, statement_id: int) -> None:
        match_statement(conn, statement_id, embedder)

    return run


def normalize_text(value: str) -> str:
    return _WHITESPACE.sub(" ", (value or "")).strip().upper()


def base_signature(description: str, payee: str = "") -> str:
    """Recurring-transaction key: normalized text without digit-bearing tokens
    (order references, store numbers), e.g. 'AMZN MKTP CA*5X25X7UI0 TORONTO ON'
    and 'AMZN MKTP CA*9Z99Q TORONTO ON' share 'AMZN MKTP TORONTO ON'."""
    text = normalize_text(description or payee)
    kept = [token for token in text.split() if not any(ch.isdigit() for ch in token)]
    return " ".join(kept)


@dataclass(frozen=True)
class Classification:
    txn_type: str
    note: str = ""
    source: str = "default"


def allowed_txn_types(account_type: str, direction: str) -> tuple[str, ...]:
    if direction == "debit":
        return ("expense",)
    if account_type == "Credit":
        return ("expense", "receivable", "payment")
    return ("deposit", "receivable", "expense")


def classify(
    *,
    account_type: str,
    direction: str,
    description: str,
    payee: str,
    is_cheque: bool,
    keywords: list[str],
    return_keywords: list[str] | tuple[str, ...] | None = None,
    deposit_keywords: list[str] | None = None,
    receivable_keywords: list[str] | None = None,
) -> Classification:
    if is_cheque:
        return Classification("expense", source="cheque")
    text = normalize_text(description or payee)

    def hit(words) -> bool:
        return any(word and word in text for word in (words or ()))

    # Payments (toward a card/line of credit) exist only on credit accounts.
    if account_type == "Credit":
        if direction == "credit":
            if hit(keywords):
                return Classification("payment", source="keyword")
            if hit(receivable_keywords):
                return Classification("receivable", source="keyword")
            effective_return = REFUND_KEYWORDS if return_keywords is None else return_keywords
            if hit(effective_return):
                return Classification("expense", "possible refund; verify", source="keyword")
            return Classification("expense", "possible refund or payment; verify")
        return Classification("expense")

    # Bank accounts: debits are expenses; credits are receivables, refunds
    # (expenses), or deposits.
    if direction == "credit":
        if hit(receivable_keywords):
            return Classification("receivable", source="keyword")
        effective_return = REFUND_KEYWORDS if return_keywords is None else return_keywords
        if hit(effective_return):
            return Classification("expense", "possible refund; verify", source="keyword")
        # Deposit keywords identify deposits explicitly; any other bank
        # credit is a deposit too (vendor matches may reclassify it to an
        # expense refund in match_statement).
        if hit(deposit_keywords):
            return Classification("deposit", source="keyword")
        return Classification("deposit")
    return Classification("expense")


_KEYWORD_TABLES = {
    "payment": "payment_keywords",
    "return": "return_keywords",
    "deposit": "deposit_keywords",
    "receivable": "receivable_keywords",
}


def _keyword_list(
    conn: sqlite3.Connection, client_id: int, kind: str
) -> list[sqlite3.Row]:
    table = _KEYWORD_TABLES[kind]
    return conn.execute(
        f"SELECT id, client_id, keyword FROM {table} "
        "WHERE (client_id IS NULL OR client_id = ?) AND keyword NOT IN "
        "(SELECT keyword FROM suppressed_keywords WHERE client_id = ? AND kind = ?) "
        "ORDER BY keyword",
        (client_id, client_id, kind),
    ).fetchall()


def list_keywords(conn: sqlite3.Connection, client_id: int) -> list[sqlite3.Row]:
    return _keyword_list(conn, client_id, "payment")


def list_return_keywords(conn: sqlite3.Connection, client_id: int) -> list[sqlite3.Row]:
    return _keyword_list(conn, client_id, "return")


def list_deposit_keywords(conn: sqlite3.Connection, client_id: int) -> list[sqlite3.Row]:
    return _keyword_list(conn, client_id, "deposit")


def list_receivable_keywords(conn: sqlite3.Connection, client_id: int) -> list[sqlite3.Row]:
    return _keyword_list(conn, client_id, "receivable")


def _add_keyword(
    conn: sqlite3.Connection, client_id: int, keyword: str, kind: str
) -> int:
    get_client(conn, client_id)
    cleaned = normalize_text(keyword)
    if not cleaned:
        raise ValidationError("Keyword is required.")
    if len(cleaned) > 60:
        raise ValidationError("Keyword must be 60 characters or fewer.")
    table = _KEYWORD_TABLES[kind]

    suppressed = conn.execute(
        "SELECT 1 FROM suppressed_keywords WHERE client_id = ? AND kind = ? AND keyword = ?",
        (client_id, kind, cleaned),
    ).fetchone()
    if suppressed is not None:
        # Re-adding a removed seed restores it for this client.
        existing_row = conn.execute(
            f"SELECT id FROM {table} WHERE (client_id IS NULL OR client_id = ?) "
            "AND keyword = ? ORDER BY client_id IS NOT NULL DESC",
            (client_id, cleaned),
        ).fetchone()
        with conn:
            conn.execute(
                "DELETE FROM suppressed_keywords "
                "WHERE client_id = ? AND kind = ? AND keyword = ?",
                (client_id, kind, cleaned),
            )
            if existing_row is None:
                cursor = conn.execute(
                    f"INSERT INTO {table} (client_id, keyword) VALUES (?, ?)",
                    (client_id, cleaned),
                )
                return cursor.lastrowid
        return existing_row["id"]

    active = [row["keyword"] for row in _keyword_list(conn, client_id, kind)]
    if cleaned in active:
        raise ValidationError(f"Keyword '{cleaned}' already exists for this client.")
    with conn:
        cursor = conn.execute(
            f"INSERT INTO {table} (client_id, keyword) VALUES (?, ?)",
            (client_id, cleaned),
        )
    return cursor.lastrowid


def add_keyword(conn: sqlite3.Connection, client_id: int, keyword: str) -> int:
    return _add_keyword(conn, client_id, keyword, "payment")


def add_return_keyword(conn: sqlite3.Connection, client_id: int, keyword: str) -> int:
    return _add_keyword(conn, client_id, keyword, "return")


def add_deposit_keyword(conn: sqlite3.Connection, client_id: int, keyword: str) -> int:
    return _add_keyword(conn, client_id, keyword, "deposit")


def add_receivable_keyword(conn: sqlite3.Connection, client_id: int, keyword: str) -> int:
    return _add_keyword(conn, client_id, keyword, "receivable")


def _remove_keyword(
    conn: sqlite3.Connection, client_id: int, keyword_id: int, kind: str
) -> None:
    table = _KEYWORD_TABLES[kind]
    row = conn.execute(
        f"SELECT id, client_id, keyword FROM {table} WHERE id = ?", (keyword_id,)
    ).fetchone()
    if row is None or (row["client_id"] is not None and row["client_id"] != client_id):
        raise NotFoundError("Keyword not found.")
    with conn:
        if row["client_id"] is None:
            # Removing a global seed suppresses it for this client only.
            conn.execute(
                f"DELETE FROM {table} WHERE client_id = ? AND keyword = ?",
                (client_id, row["keyword"]),
            )
            conn.execute(
                "INSERT OR IGNORE INTO suppressed_keywords (client_id, kind, keyword) "
                "VALUES (?, ?, ?)",
                (client_id, kind, row["keyword"]),
            )
        else:
            conn.execute(f"DELETE FROM {table} WHERE id = ?", (keyword_id,))


def remove_keyword(conn: sqlite3.Connection, client_id: int, keyword_id: int) -> None:
    _remove_keyword(conn, client_id, keyword_id, "payment")


def remove_return_keyword(conn: sqlite3.Connection, client_id: int, keyword_id: int) -> None:
    _remove_keyword(conn, client_id, keyword_id, "return")


def remove_deposit_keyword(conn: sqlite3.Connection, client_id: int, keyword_id: int) -> None:
    _remove_keyword(conn, client_id, keyword_id, "deposit")


def remove_receivable_keyword(
    conn: sqlite3.Connection, client_id: int, keyword_id: int
) -> None:
    _remove_keyword(conn, client_id, keyword_id, "receivable")


_UNMATCHED_WHERE = (
    "((t.txn_type = 'expense' AND (t.vendor_id IS NULL OR t.expense_account_id IS NULL)) "
    "OR (t.txn_type = 'deposit' AND t.deposit_type_id IS NULL) "
    "OR (t.txn_type = 'receivable' AND (t.customer_id IS NULL OR t.payment_method_id IS NULL)) "
    "OR (t.txn_type = 'payment' AND t.from_account_id IS NULL))"
)


def review_counts(conn: sqlite3.Connection, statement_id: int) -> dict[str, int]:
    def count(where: str) -> int:
        return conn.execute(
            f"SELECT COUNT(*) FROM transactions t WHERE t.statement_id = ? AND {where}",
            (statement_id,),
        ).fetchone()[0]

    return {
        "all": count("1 = 1"),
        "unmatched": count(_UNMATCHED_WHERE),
        "review": count(
            f"(t.low_confidence = 1 OR t.match_notes != '' OR {_UNMATCHED_WHERE})"
        ),
        "expense": count("t.txn_type = 'expense'"),
        "deposit": count("t.txn_type = 'deposit'"),
        "receivable": count("t.txn_type = 'receivable'"),
        "payment": count("t.txn_type = 'payment'"),
    }


def list_review_transactions(
    conn: sqlite3.Connection, client_id: int, statement_id: int, view: str = "all"
) -> list[sqlite3.Row]:
    get_statement(conn, client_id, statement_id)
    clauses = "t.statement_id = ?"
    if view == "unmatched":
        clauses += f" AND {_UNMATCHED_WHERE}"
    elif view == "review":
        clauses += f" AND (t.low_confidence = 1 OR t.match_notes != '' OR {_UNMATCHED_WHERE})"
    elif view in TXN_TYPES:
        clauses += " AND t.txn_type = ?"
        params = (statement_id, view)
        return conn.execute(
            "SELECT t.*, v.name AS vendor_name, e.name AS expense_name, "
            "c.name AS customer_name, pm.name AS payment_method_name, "
            "dt.name AS deposit_type_name, fa.name AS from_account_name, "
            "p.source AS period_source "
            "FROM transactions t "
            "LEFT JOIN vendors v ON v.id = t.vendor_id "
            "LEFT JOIN expense_accounts e ON e.id = t.expense_account_id "
            "LEFT JOIN customers c ON c.id = t.customer_id "
            "LEFT JOIN payment_methods pm ON pm.id = t.payment_method_id "
            "LEFT JOIN deposit_types dt ON dt.id = t.deposit_type_id "
            "LEFT JOIN accounts fa ON fa.id = t.from_account_id "
            "JOIN statement_periods p ON p.id = t.period_id "
            f"WHERE {clauses} ORDER BY t.txn_date, t.id",
            params,
        ).fetchall()
    return conn.execute(
        "SELECT t.*, v.name AS vendor_name, e.name AS expense_name, "
        "c.name AS customer_name, pm.name AS payment_method_name, "
        "dt.name AS deposit_type_name, fa.name AS from_account_name, "
        "p.source AS period_source "
        "FROM transactions t "
        "LEFT JOIN vendors v ON v.id = t.vendor_id "
        "LEFT JOIN expense_accounts e ON e.id = t.expense_account_id "
        "LEFT JOIN customers c ON c.id = t.customer_id "
        "LEFT JOIN payment_methods pm ON pm.id = t.payment_method_id "
        "LEFT JOIN deposit_types dt ON dt.id = t.deposit_type_id "
        "LEFT JOIN accounts fa ON fa.id = t.from_account_id "
        "JOIN statement_periods p ON p.id = t.period_id "
        f"WHERE {clauses} ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()


def _code(code: str, source: str, score) -> str:
    if source == "embedding" and score is not None:
        return f"{code}={int(round(score * 100))}%"
    return code


def format_match_codes(row) -> str:
    """Letter codes for assigned fields, e.g. 'V=85% E H P' (PST) on expenses;
    on payments 'P' is the From Account."""
    parts: list[str] = []
    txn_type = row["txn_type"]
    if txn_type == "expense":
        if row["vendor_id"] is not None:
            parts.append(_code("V", row["vendor_source"], row["match_score"]))
        if row["expense_account_id"] is not None:
            parts.append(_code("E", row["expense_source"], row["expense_score"]))
    elif txn_type == "deposit":
        if row["deposit_type_id"] is not None:
            parts.append(
                _code("D", row["deposit_type_source"], row["deposit_type_score"])
            )
    elif txn_type == "receivable":
        if row["customer_id"] is not None:
            parts.append(_code("C", row["customer_source"], row["customer_score"]))
        if row["payment_method_id"] is not None:
            parts.append(
                _code("M", row["payment_method_source"], row["payment_method_score"])
            )
    elif txn_type == "payment":
        if row["from_account_id"] is not None:
            parts.append(_code("P", row["from_account_source"], None))
    if txn_type in ("expense", "deposit", "receivable"):
        if row["hst_gst_tax_id"] is not None:
            parts.append("H")
        if row["pst_tax_id"] is not None:
            parts.append("P")
    return " ".join(parts) if parts else "None"


def _keyword_item_map(conn, client_id, kind):
    """(keyword, item_id) pairs sorted longest-first for rule assignment."""
    pairs = [
        (row["keyword"], row["item_id"])
        for row in lists_service.keyword_items(conn, client_id, kind)
    ]
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _keyword_item_hit(text, pairs):
    for keyword, item_id in pairs:
        if keyword and keyword in text:
            return item_id
    return None


def match_statement(
    conn: sqlite3.Connection,
    statement_id: int,
    embedder: EmbeddingClient | None = None,
) -> None:
    statement = get_statement(conn, _statement_client(conn, statement_id), statement_id)
    client_id = statement.client_id
    account_type = _account_type(conn, statement_id)
    keywords = [row["keyword"] for row in list_keywords(conn, client_id)]
    return_keywords = [row["keyword"] for row in list_return_keywords(conn, client_id)]
    deposit_keywords = [row["keyword"] for row in list_deposit_keywords(conn, client_id)]
    receivable_keywords = [
        row["keyword"] for row in list_receivable_keywords(conn, client_id)
    ]
    vendors = vendors_service.list_vendors(conn, client_id)
    customers = customers_service.list_customers(conn, client_id)
    expense_accounts = _active_expense_accounts(conn, client_id)
    aliases_by_vendor = {
        vendor.id: [a.alias for a in vendors_service.list_aliases(conn, client_id, vendor.id)]
        for vendor in vendors
    }
    aliases_by_customer = {
        customer.id: [
            a.alias for a in customers_service.list_aliases(conn, client_id, customer.id)
        ]
        for customer in customers
    }
    deposit_keyword_items = _keyword_item_map(conn, client_id, "deposit_type")
    payment_method_keyword_items = _keyword_item_map(conn, client_id, "payment_method")

    rows = conn.execute(
        "SELECT t.id, t.description, t.direction, t.payee, t.txn_type, t.txn_type_source, "
        "t.vendor_id, t.expense_account_id, t.customer_id, t.payment_method_id, "
        "t.deposit_type_id, t.from_account_id, "
        "t.vendor_source, t.expense_source, t.customer_source, t.payment_method_source, "
        "t.deposit_type_source, t.from_account_source, p.source AS period_source "
        "FROM transactions t JOIN statement_periods p ON p.id = t.period_id "
        "WHERE t.statement_id = ? ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()

    cache = _EmbeddingCache(conn, client_id, embedder)
    updates: list[dict] = []

    for row in rows:
        is_cheque = row["period_source"] == "cheque" or bool(row["payee"])
        text = normalize_text(row["description"] or row["payee"])
        notes: list[str] = []
        manual_type = row["txn_type_source"] == "manual"
        txn_type_source = row["txn_type_source"]
        if manual_type:
            txn_type = row["txn_type"]
        else:
            result = classify(
                account_type=account_type,
                direction=row["direction"],
                description=row["description"],
                payee=row["payee"],
                is_cheque=is_cheque,
                keywords=keywords,
                return_keywords=return_keywords,
                deposit_keywords=deposit_keywords,
                receivable_keywords=receivable_keywords,
            )
            txn_type = result.txn_type
            txn_type_source = result.source
            if result.note:
                notes.append(result.note)

        def preserved(field, source_field):
            return row[field] if row[source_field] == "manual" else None

        vendor_id = preserved("vendor_id", "vendor_source")
        vendor_source = "manual" if vendor_id is not None else ""
        expense_id = preserved("expense_account_id", "expense_source")
        expense_source = "manual" if expense_id is not None else ""
        customer_id = preserved("customer_id", "customer_source")
        customer_source = "manual" if customer_id is not None else ""
        payment_method_id = preserved("payment_method_id", "payment_method_source")
        payment_method_source = "manual" if payment_method_id is not None else ""
        deposit_type_id = preserved("deposit_type_id", "deposit_type_source")
        deposit_type_source = "manual" if deposit_type_id is not None else ""
        from_account_id = preserved("from_account_id", "from_account_source")
        from_account_source = "manual" if from_account_id is not None else ""

        ruled_vendor = None
        if txn_type in ("expense", "deposit") and vendor_id is None and not manual_type:
            ruled_vendor = _rule_vendor(text, row["payee"], vendors, aliases_by_vendor)
        if txn_type == "deposit" and ruled_vendor is not None:
            txn_type = "expense"
            notes.append("vendor refund; verify")

        if txn_type == "expense":
            if ruled_vendor is not None:
                vendor_id, vendor_source = ruled_vendor, "alias"
            if vendor_id is not None and expense_id is None and expense_source != "manual":
                default_id = next(
                    (v.default_expense_account_id for v in vendors if v.id == vendor_id), None
                )
                if default_id is not None and any(e["id"] == default_id for e in expense_accounts):
                    expense_id, expense_source = default_id, "vendor_default"
        elif txn_type == "receivable":
            if customer_id is None and not manual_type:
                ruled_customer = _rule_entity(
                    text, row["payee"], customers, aliases_by_customer
                )
                if ruled_customer is not None:
                    customer_id, customer_source = ruled_customer, "alias"
            if payment_method_id is None and not manual_type:
                hit_id = _keyword_item_hit(text, payment_method_keyword_items)
                if hit_id is not None:
                    payment_method_id, payment_method_source = hit_id, "keyword"
        elif txn_type == "deposit":
            if deposit_type_id is None and not manual_type:
                hit_id = _keyword_item_hit(text, deposit_keyword_items)
                if hit_id is not None:
                    deposit_type_id, deposit_type_source = hit_id, "keyword"

        updates.append(
            {
                "id": row["id"],
                "txn_type": txn_type,
                "txn_type_source": txn_type_source,
                "vendor_id": vendor_id,
                "vendor_source": vendor_source,
                "match_score": None,
                "expense_id": expense_id,
                "expense_source": expense_source,
                "expense_score": None,
                "customer_id": customer_id,
                "customer_source": customer_source,
                "customer_score": None,
                "payment_method_id": payment_method_id,
                "payment_method_source": payment_method_source,
                "payment_method_score": None,
                "deposit_type_id": deposit_type_id,
                "deposit_type_source": deposit_type_source,
                "deposit_type_score": None,
                "from_account_id": from_account_id,
                "from_account_source": from_account_source,
                "notes": "; ".join(notes),
            }
        )

    if embedder is not None:
        _embed_pass(
            conn, cache, updates, rows, vendors, aliases_by_vendor, expense_accounts,
            customers, aliases_by_customer,
            lists_service.list_items(conn, client_id, "payment_method"),
            client_id, statement_id, account_type,
        )

    with conn:
        conn.executemany(
            "UPDATE transactions SET txn_type = ?, txn_type_source = ?, vendor_id = ?, "
            "vendor_source = ?, expense_account_id = ?, expense_source = ?, expense_score = ?, "
            "customer_id = ?, customer_source = ?, customer_score = ?, "
            "payment_method_id = ?, payment_method_source = ?, payment_method_score = ?, "
            "deposit_type_id = ?, deposit_type_source = ?, deposit_type_score = ?, "
            "from_account_id = ?, from_account_source = ?, match_score = ?, "
            "excluded = 0, exclude_reason = '', match_notes = ? WHERE id = ?",
            [
                (
                    u["txn_type"], u["txn_type_source"], u["vendor_id"], u["vendor_source"],
                    u["expense_id"], u["expense_source"], u["expense_score"],
                    u["customer_id"], u["customer_source"], u["customer_score"],
                    u["payment_method_id"], u["payment_method_source"],
                    u["payment_method_score"],
                    u["deposit_type_id"], u["deposit_type_source"], u["deposit_type_score"],
                    u["from_account_id"], u["from_account_source"], u["match_score"],
                    u["notes"], u["id"],
                )
                for u in updates
            ],
        )


def _history_references(
    conn, client_id, statement_id, vendor_ids, expense_ids,
    customer_ids=(), payment_method_ids=(),
):
    """Past transaction descriptions (other statements, any source) to use as
    embedding references, split into manual and other buckets per vendor /
    expense account / customer / payment method. Manual matchings are
    preferred over all other candidates.
    """
    buckets: dict[str, dict] = {
        "vendor_manual": {},
        "vendor_other": {},
        "expense_manual": {},
        "expense_other": {},
        "customer_manual": {},
        "customer_other": {},
        "payment_method_manual": {},
        "payment_method_other": {},
        "type_manual": {},
        "type_other": {},
    }
    rows = conn.execute(
        "SELECT t.vendor_id, t.vendor_source, t.expense_account_id, t.expense_source, "
        "t.customer_id, t.customer_source, t.payment_method_id, t.payment_method_source, "
        "t.txn_type, t.txn_type_source, "
        "t.description, t.payee FROM transactions t "
        "JOIN statements s ON s.id = t.statement_id "
        "WHERE s.client_id = ? AND t.statement_id != ? "
        "ORDER BY t.txn_date DESC, t.id DESC",
        (client_id, statement_id),
    ).fetchall()
    for row in rows:
        text = base_signature(row["description"], row["payee"]) or normalize_text(
            row["description"] or row["payee"]
        )
        if not text:
            continue
        for ref_id, source, bucket_names, valid_ids in (
            (row["vendor_id"], row["vendor_source"], ("vendor_manual", "vendor_other"), vendor_ids),
            (
                row["expense_account_id"],
                row["expense_source"],
                ("expense_manual", "expense_other"),
                expense_ids,
            ),
            (
                row["customer_id"],
                row["customer_source"],
                ("customer_manual", "customer_other"),
                customer_ids,
            ),
            (
                row["payment_method_id"],
                row["payment_method_source"],
                ("payment_method_manual", "payment_method_other"),
                payment_method_ids,
            ),
            (
                row["txn_type"],
                row["txn_type_source"],
                ("type_manual", "type_other"),
                set(TXN_TYPES),
            ),
        ):
            if ref_id is None or ref_id not in valid_ids:
                continue
            bucket = buckets[bucket_names[0] if source == "manual" else bucket_names[1]]
            texts = bucket.setdefault(ref_id, [])
            if text not in texts and len(texts) < HISTORY_REFERENCE_LIMIT:
                texts.append(text)
    return buckets


def _candidates(cache, kind, texts):
    vectors = cache.vectors(kind, texts)
    return [
        (ref_id, vectors[(ref_id, text)])
        for ref_id, text in texts
        if (ref_id, text) in vectors
    ]


def _best_over_floor(vector, tiers, floor):
    """Best candidate at or over the floor. Earlier tiers win outright, so a
    manual previous matching outweighs a stronger name/alias/other-history match."""
    for tier in tiers:
        best = best_match(vector, tier)
        if best is not None and best[1] >= floor:
            return best
    return None


def _embed_pass(
    conn, cache, updates, rows, vendors, aliases_by_vendor, expense_accounts,
    customers, aliases_by_customer, payment_methods,
    client_id, statement_id, account_type="Bank",
) -> None:
    by_id = {row["id"]: row for row in rows}
    vendor_ids = {vendor.id for vendor in vendors}
    expense_ids = {e["id"] for e in expense_accounts}
    customer_ids = {customer.id for customer in customers}
    payment_method_ids = {method.id for method in payment_methods}
    history = _history_references(
        conn, client_id, statement_id, vendor_ids, expense_ids,
        customer_ids, payment_method_ids,
    )

    vendor_manual_texts = [
        (vendor_id, text)
        for vendor_id, texts in history["vendor_manual"].items()
        for text in texts
    ]
    vendor_other_texts: list[tuple[int, str]] = []
    for vendor in vendors:
        vendor_other_texts.append((vendor.id, vendor.name))
        for alias in aliases_by_vendor.get(vendor.id, []):
            vendor_other_texts.append((vendor.id, alias))
    vendor_other_texts.extend(
        (vendor_id, text)
        for vendor_id, texts in history["vendor_other"].items()
        for text in texts
    )
    vendor_tiers = [
        _candidates(cache, "vendor", vendor_manual_texts),
        _candidates(cache, "vendor", vendor_other_texts),
    ]

    expense_manual_texts = [
        (expense_id, text)
        for expense_id, texts in history["expense_manual"].items()
        for text in texts
    ]
    expense_other_names = [(e["id"], e["name"]) for e in expense_accounts]
    expense_other_texts = expense_other_names + [
        (expense_id, text)
        for expense_id, texts in history["expense_other"].items()
        for text in texts
    ]
    expense_tiers = [
        _candidates(cache, "expense_account", expense_manual_texts),
        _candidates(cache, "expense_account", expense_other_texts),
    ]

    def _tiers(cache_kind, manual_bucket, other_bucket, named_items, aliases_by_item):
        manual_texts = [
            (ref_id, text)
            for ref_id, texts in history[manual_bucket].items()
            for text in texts
        ]
        other_texts: list[tuple[int, str]] = []
        for item in named_items:
            other_texts.append((item.id, item.name))
            for alias in aliases_by_item.get(item.id, []):
                other_texts.append((item.id, alias))
        other_texts.extend(
            (ref_id, text)
            for ref_id, texts in history[other_bucket].items()
            for text in texts
        )
        return [
            _candidates(cache, cache_kind, manual_texts),
            _candidates(cache, cache_kind, other_texts),
        ]

    customer_tiers = _tiers(
        "customer", "customer_manual", "customer_other", customers, aliases_by_customer
    )
    payment_method_tiers = _tiers(
        "payment_method",
        "payment_method_manual",
        "payment_method_other",
        payment_methods,
        {},
    )

    def _apply(needed, tiers, floor, confident, id_key, source_key, score_key, note):
        if not needed or not any(tiers):
            return
        texts = {
            u["id"]: normalize_text(by_id[u["id"]]["description"] or by_id[u["id"]]["payee"])
            for u in needed
        }
        usable = {tid: text for tid, text in texts.items() if text}
        if not usable:
            return
        vectors = cache.embed_texts(list(usable.values()))
        by_text = dict(zip(usable.values(), vectors, strict=True))
        for update in needed:
            text = texts[update["id"]]
            if not text:
                continue
            best = _best_over_floor(by_text[text], tiers, floor)
            if best is not None:
                update[id_key], update[source_key], update[score_key] = (
                    best[0],
                    "embedding",
                    best[1],
                )
                if best[1] < confident:
                    update["notes"] = (update["notes"] + "; " if update["notes"] else "") + note

    # Transaction-type guessing for rows no keyword/manual rule claimed:
    # previous matchings' types first (manual tier wins), then type labels
    # plus non-manual history. Only types allowed for the row's
    # account/direction matrix are eligible.
    def _direct_candidates(pairs):
        if not pairs:
            return []
        vectors = cache.embed_texts([text for _, text in pairs])
        return [(ref_id, vector) for (ref_id, _), vector in zip(pairs, vectors, strict=True)]

    _type_needed = [
        u
        for u in updates
        if u["txn_type_source"] in ("default", "embedding")
        and len(allowed_txn_types(account_type, by_id[u["id"]]["direction"])) > 1
    ]
    _type_manual_texts = [
        (TXN_TYPES.index(t), text)
        for t, texts in history["type_manual"].items()
        for text in texts
    ]
    _type_other_texts = [
        (TXN_TYPES.index(t), text)
        for t, texts in history["type_other"].items()
        for text in texts
    ] + [(i, TXN_TYPE_LABELS[t]) for i, t in enumerate(TXN_TYPES)]
    _type_tiers = (
        [
            _direct_candidates(_type_manual_texts),
            _direct_candidates(_type_other_texts),
        ]
        if _type_needed
        else [[], []]
    )
    if _type_needed and any(_type_tiers):
        _texts = {
            u["id"]: normalize_text(by_id[u["id"]]["description"] or by_id[u["id"]]["payee"])
            for u in _type_needed
        }
        _usable = {tid: text for tid, text in _texts.items() if text}
        if _usable:
            _vectors = cache.embed_texts(list(_usable.values()))
            _by_text = dict(zip(_usable.values(), _vectors, strict=True))
            for _update in _type_needed:
                _text = _texts[_update["id"]]
                if not _text:
                    continue
                _allowed = {
                    TXN_TYPES.index(t)
                    for t in allowed_txn_types(account_type, by_id[_update["id"]]["direction"])
                }
                _chosen = None
                for _tier in _type_tiers:
                    _filtered = [c for c in _tier if c[0] in _allowed]
                    _best = best_match(_by_text[_text], _filtered)
                    if _best is not None and _best[1] >= TYPE_GUESS_FLOOR:
                        _chosen = _best
                        break
                if _chosen is not None:
                    _update["txn_type"] = TXN_TYPES[_chosen[0]]
                    _update["txn_type_source"] = "embedding"
                    if _chosen[1] < TYPE_CONFIDENT:
                        _update["notes"] = (
                            _update["notes"] + "; " if _update["notes"] else ""
                        ) + "transaction type guessed; verify"

    _apply(
        [u for u in updates if u["txn_type"] == "expense" and u["vendor_id"] is None
         and u["vendor_source"] != "manual"],
        vendor_tiers, VENDOR_GUESS_FLOOR, VENDOR_CONFIDENT,
        "vendor_id", "vendor_source", "match_score", "vendor guessed; verify",
    )
    _apply(
        [u for u in updates if u["txn_type"] == "expense" and u["expense_id"] is None
         and u["expense_source"] != "manual"],
        expense_tiers, EXPENSE_GUESS_FLOOR, EXPENSE_CONFIDENT,
        "expense_id", "expense_source", "expense_score",
        "expense account guessed; verify",
    )
    _apply(
        [u for u in updates if u["txn_type"] == "receivable" and u["customer_id"] is None
         and u["customer_source"] != "manual"],
        customer_tiers, CUSTOMER_GUESS_FLOOR, CUSTOMER_CONFIDENT,
        "customer_id", "customer_source", "customer_score", "customer guessed; verify",
    )
    _apply(
        [u for u in updates if u["txn_type"] == "receivable"
         and u["payment_method_id"] is None and u["payment_method_source"] != "manual"],
        payment_method_tiers, PAYMENT_METHOD_GUESS_FLOOR, PAYMENT_METHOD_CONFIDENT,
        "payment_method_id", "payment_method_source", "payment_method_score",
        "payment method guessed; verify",
    )


_KEEP = object()
_KEEP_TAX = _KEEP


def _check_tax(
    conn: sqlite3.Connection,
    client_id: int,
    tax_id: int | None,
    kind: str,
    current_id: int | None,
) -> None:
    if tax_id is None or tax_id == current_id:
        return
    try:
        tax = taxes_service.get_tax(conn, client_id, tax_id)  # type: ignore[arg-type]
    except NotFoundError:
        raise ValidationError("Choose an active tax for this client.")
    if tax.kind != kind or tax.archived:
        raise ValidationError("Choose an active tax for this client.")


def _check_customer(conn, client_id, customer_id, current_id):
    if customer_id is None or customer_id == current_id:
        return
    try:
        customer = customers_service.get_customer(conn, client_id, customer_id)
    except NotFoundError:
        raise ValidationError("Choose an active customer.")
    if customer.archived:
        raise ValidationError("Choose an active customer.")


def _check_list_item(conn, client_id, kind, item_id, current_id):
    if item_id is None or item_id == current_id:
        return
    try:
        item = lists_service.get_item(conn, client_id, kind, item_id)
    except NotFoundError:
        raise ValidationError("Choose an active option for this client.")
    if item.archived:
        raise ValidationError("Choose an active option for this client.")


def _check_account(conn, client_id, account_id, current_id):
    if account_id is None or account_id == current_id:
        return
    row = conn.execute(
        "SELECT archived FROM accounts WHERE id = ? AND client_id = ?",
        (account_id, client_id),
    ).fetchone()
    if row is None or row["archived"]:
        raise ValidationError("Choose an active account for this client.")


def assign_transaction(
    conn: sqlite3.Connection,
    client_id: int,
    statement_id: int,
    transaction_id: int,
    vendor_id: int | None = None,
    expense_account_id: int | None = None,
    *,
    hst_gst_tax_id=_KEEP,
    pst_tax_id=_KEEP,
    txn_type=_KEEP,
    customer_id=_KEEP,
    payment_method_id=_KEEP,
    deposit_type_id=_KEEP,
    from_account_id=_KEEP,
) -> None:
    get_statement(conn, client_id, statement_id)
    row = conn.execute(
        "SELECT * FROM transactions WHERE id = ? AND statement_id = ?",
        (transaction_id, statement_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Transaction not found.")

    if vendor_id is not None:
        vendor = vendors_service.get_vendor(conn, client_id, vendor_id)
        if vendor.archived:
            raise ValidationError("Choose an active vendor.")
    if expense_account_id is not None:
        expense = conn.execute(
            "SELECT archived FROM expense_accounts WHERE id = ? AND client_id = ?",
            (expense_account_id, client_id),
        ).fetchone()
        if expense is None or expense["archived"]:
            raise ValidationError("Choose an active expense account.")

    def resolve(param, current_id, current_source):
        if param is _KEEP:
            return current_id, current_source
        return param, ("manual" if param is not None else "")

    if txn_type is _KEEP:
        resolved_type, resolved_type_source = row["txn_type"], row["txn_type_source"]
    else:
        if txn_type not in TXN_TYPES:
            raise ValidationError("Choose a valid transaction type.")
        if txn_type not in allowed_txn_types(
            _account_type(conn, statement_id), row["direction"]
        ):
            raise ValidationError("That transaction type is not valid for this row.")
        resolved_type, resolved_type_source = txn_type, "manual"

    resolved_hst_gst = (
        row["hst_gst_tax_id"] if hst_gst_tax_id is _KEEP else hst_gst_tax_id
    )
    resolved_pst = row["pst_tax_id"] if pst_tax_id is _KEEP else pst_tax_id
    _check_tax(conn, client_id, resolved_hst_gst, "hst_gst", row["hst_gst_tax_id"])
    _check_tax(conn, client_id, resolved_pst, "pst", row["pst_tax_id"])

    resolved_customer, customer_source = resolve(
        customer_id, row["customer_id"], row["customer_source"]
    )
    resolved_method, method_source = resolve(
        payment_method_id, row["payment_method_id"], row["payment_method_source"]
    )
    resolved_deposit_type, deposit_type_source = resolve(
        deposit_type_id, row["deposit_type_id"], row["deposit_type_source"]
    )
    resolved_from, from_source = resolve(
        from_account_id, row["from_account_id"], row["from_account_source"]
    )
    _check_customer(conn, client_id, resolved_customer, row["customer_id"])
    _check_list_item(
        conn, client_id, "payment_method", resolved_method, row["payment_method_id"]
    )
    _check_list_item(
        conn, client_id, "deposit_type", resolved_deposit_type, row["deposit_type_id"]
    )
    _check_account(conn, client_id, resolved_from, row["from_account_id"])

    with conn:
        conn.execute(
            "UPDATE transactions SET txn_type = ?, txn_type_source = ?, vendor_id = ?, "
            "expense_account_id = ?, vendor_source = ?, expense_source = ?, "
            "customer_id = ?, customer_source = ?, payment_method_id = ?, "
            "payment_method_source = ?, deposit_type_id = ?, deposit_type_source = ?, "
            "from_account_id = ?, from_account_source = ?, match_score = NULL, "
            "expense_score = NULL, customer_score = NULL, payment_method_score = NULL, "
            "deposit_type_score = NULL, excluded = 0, exclude_reason = '', "
            "match_notes = '', hst_gst_tax_id = ?, pst_tax_id = ? WHERE id = ?",
            (
                resolved_type,
                resolved_type_source,
                vendor_id,
                expense_account_id,
                "manual" if vendor_id is not None else "",
                "manual" if expense_account_id is not None else "",
                resolved_customer,
                customer_source,
                resolved_method,
                method_source,
                resolved_deposit_type,
                deposit_type_source,
                resolved_from,
                from_source,
                resolved_hst_gst,
                resolved_pst,
                transaction_id,
            ),
        )

    if vendor_id is not None and resolved_type == "expense":
        _learn_alias(conn, client_id, statement_id, vendor_id, row)
        _propagate_manual(conn, client_id, vendor_id, expense_account_id, row)
    if (
        customer_id is not _KEEP
        and resolved_customer is not None
        and resolved_type == "receivable"
    ):
        _learn_customer_alias(conn, client_id, resolved_customer, row)


def _learn_alias(conn, client_id, statement_id, vendor_id, row) -> None:
    text = normalize_text(row["description"] or row["payee"])[:100]
    if not text:
        return
    try:
        vendors_service.add_alias(conn, client_id, vendor_id, text)
    except ValidationError:
        return  # already an alias, or owned by another vendor


def _learn_customer_alias(conn, client_id, customer_id, row) -> None:
    text = normalize_text(row["description"] or row["payee"])[:100]
    if not text:
        return
    try:
        customers_service.add_alias(conn, client_id, customer_id, text)
    except ValidationError:
        return


def _propagate_manual(conn, client_id, vendor_id, expense_account_id, source_row) -> None:
    """Apply a manual vendor (and expense, when chosen) to every other included
    transaction for this client whose base description matches."""
    target = base_signature(source_row["description"], source_row["payee"])
    if len(target) < 6:
        return
    rows = conn.execute(
        "SELECT t.id, t.description, t.payee FROM transactions t "
        "JOIN statements s ON s.id = t.statement_id "
        "WHERE s.client_id = ? AND t.id != ? AND t.txn_type = 'expense' "
        "AND t.vendor_id IS NULL AND t.vendor_source != 'manual'",
        (client_id, source_row["id"]),
    ).fetchall()
    with conn:
        for row in rows:
            if base_signature(row["description"], row["payee"]) != target:
                continue
            if expense_account_id is not None:
                conn.execute(
                    "UPDATE transactions SET vendor_id = ?, vendor_source = 'alias', "
                    "expense_account_id = ?, expense_source = 'manual' WHERE id = ?",
                    (vendor_id, expense_account_id, row["id"]),
                )
            else:
                conn.execute(
                    "UPDATE transactions SET vendor_id = ?, vendor_source = 'alias' WHERE id = ?",
                    (vendor_id, row["id"]),
                )


def _get_txn(conn, client_id, statement_id, transaction_id):
    get_statement(conn, client_id, statement_id)
    row = conn.execute(
        "SELECT * FROM transactions WHERE id = ? AND statement_id = ?",
        (transaction_id, statement_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("Transaction not found.")
    return row


def _combine_date(current_iso: str, full_date=None, year=None, month=None) -> date:
    try:
        current = date.fromisoformat(current_iso)
    except ValueError:
        raise ValidationError("Stored transaction date is invalid.")
    if full_date:
        try:
            return date.fromisoformat(str(full_date).strip())
        except ValueError:
            raise ValidationError("Enter a valid full date (YYYY-MM-DD).")
    new_year, new_month = current.year, current.month
    if year not in (None, ""):
        try:
            new_year = int(str(year).strip())
        except ValueError:
            raise ValidationError("Year must be a four-digit year.")
    if month not in (None, ""):
        try:
            new_month = int(str(month).strip())
        except ValueError:
            raise ValidationError("Month must be a number from 1 to 12.")
    try:
        return date(new_year, new_month, current.day)
    except ValueError:
        raise ValidationError("That year/month is not valid for this date's day.")


def update_txn_date(conn, client_id, statement_id, transaction_id, full_date=None, year=None, month=None) -> None:
    row = _get_txn(conn, client_id, statement_id, transaction_id)
    new_date = _combine_date(row["txn_date"], full_date, year, month)
    with conn:
        conn.execute(
            "UPDATE transactions SET txn_date = ? WHERE id = ?", (new_date.isoformat(), transaction_id)
        )


def update_txn_amount(conn, client_id, statement_id, transaction_id, amount=None, direction=None) -> None:
    _get_txn(conn, client_id, statement_id, transaction_id)
    text = str(amount or "").strip().replace("$", "").replace(",", "")
    if not text:
        raise ValidationError("Amount is required.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ValidationError("Amount must be a number, for example 123.45.")
    scaled = value * 100
    if value < 0 or scaled != scaled.to_integral_value():
        raise ValidationError("Amount must be zero or more, with at most two decimal places.")
    cents = int(scaled)
    if direction not in (None, "") and direction not in ("debit", "credit"):
        raise ValidationError("Choose debit or credit.")
    with conn:
        if direction:
            conn.execute(
                "UPDATE transactions SET amount_cents = ?, direction = ? WHERE id = ?",
                (cents, direction, transaction_id),
            )
        else:
            conn.execute(
                "UPDATE transactions SET amount_cents = ? WHERE id = ?", (cents, transaction_id)
            )


def update_txn_description(conn, client_id, statement_id, transaction_id, description=None) -> None:
    _get_txn(conn, client_id, statement_id, transaction_id)
    text = str(description or "").strip()
    if not text:
        raise ValidationError("Description is required.")
    if len(text) > 1000:
        raise ValidationError("Description must be 1000 characters or fewer.")
    with conn:
        conn.execute(
            "UPDATE transactions SET description = ? WHERE id = ?", (text, transaction_id)
        )


def _bulk_rows(conn, client_id, statement_id, transaction_ids):
    get_statement(conn, client_id, statement_id)
    ids = list(dict.fromkeys(int(t) for t in transaction_ids))
    if not ids:
        raise ValidationError("Select at least one transaction.")
    placeholders = ", ".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM transactions WHERE statement_id = ? AND id IN ({placeholders})",
        (statement_id, *ids),
    ).fetchall()
    if len(rows) != len(ids):
        raise NotFoundError("Transaction not found.")
    return rows


def bulk_update_txn_dates(conn, client_id, statement_id, transaction_ids, full_date=None, year=None, month=None) -> None:
    rows = _bulk_rows(conn, client_id, statement_id, transaction_ids)
    updates = [
        (_combine_date(row["txn_date"], full_date, year, month).isoformat(), row["id"])
        for row in rows
    ]
    with conn:
        conn.executemany("UPDATE transactions SET txn_date = ? WHERE id = ?", updates)


def bulk_set_txn_type(conn, client_id, statement_id, transaction_ids, txn_type) -> None:
    if txn_type not in TXN_TYPES:
        raise ValidationError("Choose a valid transaction type.")
    rows = _bulk_rows(conn, client_id, statement_id, transaction_ids)
    account_type = _account_type(conn, statement_id)
    for row in rows:
        if txn_type not in allowed_txn_types(account_type, row["direction"]):
            raise ValidationError("That transaction type is not valid for every selected row.")
    with conn:
        conn.executemany(
            "UPDATE transactions SET txn_type = ?, txn_type_source = 'manual' WHERE id = ?",
            [(txn_type, row["id"]) for row in rows],
        )


def bulk_set_tax(conn, client_id, statement_id, transaction_ids, kind, tax_id) -> None:
    if kind not in ("hst_gst", "pst"):
        raise ValidationError("Choose HST/GST or PST.")
    rows = _bulk_rows(conn, client_id, statement_id, transaction_ids)
    for row in rows:
        _check_tax(conn, client_id, tax_id, kind, row[f"{kind}_tax_id"])
    column = "hst_gst_tax_id" if kind == "hst_gst" else "pst_tax_id"
    with conn:
        for row in rows:
            if row["txn_type"] == "payment":
                continue
            conn.execute(
                f"UPDATE transactions SET {column} = ? WHERE id = ?", (tax_id, row["id"])
            )


def bulk_assign_field(conn, client_id, statement_id, transaction_ids, field, value_id) -> None:
    expected = {
        "vendor": "expense",
        "expense": "expense",
        "customer": "receivable",
        "payment_method": "receivable",
        "deposit_type": "deposit",
        "from_account": "payment",
    }.get(field)
    if expected is None:
        raise ValidationError("Unknown bulk assignment.")
    rows = _bulk_rows(conn, client_id, statement_id, transaction_ids)
    if any(row["txn_type"] != expected for row in rows):
        raise ValidationError(
            f"Select only {TXN_TYPE_LABELS[expected]} transactions for this assignment."
        )
    for row in rows:
        if field == "vendor":
            assign_transaction(conn, client_id, statement_id, row["id"], value_id, row["expense_account_id"])
        elif field == "expense":
            assign_transaction(conn, client_id, statement_id, row["id"], row["vendor_id"], value_id)
        elif field == "customer":
            assign_transaction(conn, client_id, statement_id, row["id"], row["vendor_id"], row["expense_account_id"], customer_id=value_id)
        elif field == "payment_method":
            assign_transaction(conn, client_id, statement_id, row["id"], row["vendor_id"], row["expense_account_id"], payment_method_id=value_id)
        elif field == "deposit_type":
            assign_transaction(conn, client_id, statement_id, row["id"], row["vendor_id"], row["expense_account_id"], deposit_type_id=value_id)
        elif field == "from_account":
            assign_transaction(conn, client_id, statement_id, row["id"], row["vendor_id"], row["expense_account_id"], from_account_id=value_id)


def _rule_entity(text, payee, items, aliases_by_item):
    payee_norm = normalize_text(payee)
    if payee_norm:
        for item in items:
            if normalize_text(item.name) == payee_norm:
                return item.id
            if payee_norm in {normalize_text(a) for a in aliases_by_item.get(item.id, [])}:
                return item.id
    best: tuple[int, int] | None = None  # (item id, alias length)
    text_signature = base_signature(text)
    for item in items:
        candidates = [normalize_text(item.name)] + [
            normalize_text(a) for a in aliases_by_item.get(item.id, [])
        ]
        for candidate in candidates:
            if not candidate:
                continue
            if candidate in text or (
                text_signature and base_signature(candidate) == text_signature
            ):
                if best is None or len(candidate) > best[1]:
                    best = (item.id, len(candidate))
    return best[0] if best else None


def _rule_vendor(text, payee, vendors, aliases_by_vendor):
    return _rule_entity(text, payee, vendors, aliases_by_vendor)


def _active_expense_accounts(conn, client_id):
    return conn.execute(
        "SELECT id, name FROM expense_accounts WHERE client_id = ? AND archived = 0 ORDER BY name",
        (client_id,),
    ).fetchall()


def _account_type(conn, statement_id) -> str:
    row = conn.execute(
        "SELECT a.account_type FROM statements s JOIN accounts a ON a.id = s.account_id WHERE s.id = ?",
        (statement_id,),
    ).fetchone()
    return row["account_type"]


def _statement_client(conn, statement_id) -> int:
    row = conn.execute(
        "SELECT client_id FROM statements WHERE id = ?", (statement_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("Statement not found.")
    return row["client_id"]


class _EmbeddingCache:
    def __init__(self, conn, client_id, embedder):
        self.conn = conn
        self.client_id = client_id
        self.embedder = embedder

    def vectors(self, kind: str, items: list[tuple[int, str]]) -> dict[tuple[int, str], list[float]]:
        result: dict[tuple[int, str], list[float]] = {}
        missing: list[tuple[int, str]] = []
        for ref_id, text in items:
            row = self.conn.execute(
                "SELECT vector, text FROM embeddings WHERE kind = ? AND ref_id = ? AND model = ?",
                (kind, ref_id, self.embedder.model),
            ).fetchone()
            if row is not None and row["text"] == text:
                result[(ref_id, text)] = unpack_vector(row["vector"])
            else:
                missing.append((ref_id, text))
        if missing:
            vectors = self.embedder.embed([text for _, text in missing])
            with self.conn:
                for (ref_id, text), vector in zip(missing, vectors, strict=True):
                    result[(ref_id, text)] = vector
                    self.conn.execute(
                        "INSERT INTO embeddings (client_id, kind, ref_id, model, dimensions, vector, text) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT (kind, ref_id, model) DO UPDATE SET vector = excluded.vector, "
                        "text = excluded.text, dimensions = excluded.dimensions",
                        (
                            self.client_id, kind, ref_id, self.embedder.model,
                            len(vector), pack_vector(vector), text,
                        ),
                    )
        return result

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return self.embedder.embed(texts)
