from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ibk.config import Config
from ibk.services import vendors as vendors_service
from ibk.services.clients import NotFoundError, ValidationError, get_client
from ibk.services.embeddings import EmbeddingClient, best_match, pack_vector, unpack_vector
from ibk.services.statements import get_statement

Matcher = Callable[[sqlite3.Connection, int], None]

VENDOR_GUESS_FLOOR = 0.55
VENDOR_CONFIDENT = 0.82
EXPENSE_GUESS_FLOOR = 0.50
EXPENSE_CONFIDENT = 0.75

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
    excluded: bool
    reason: str
    note: str = ""


def classify(
    *,
    account_type: str,
    direction: str,
    description: str,
    payee: str,
    is_cheque: bool,
    keywords: list[str],
) -> Classification:
    if is_cheque:
        return Classification(False, "")
    text = normalize_text(description or payee)
    keyword_hit = any(keyword and keyword in text for keyword in keywords)

    refund_hit = any(word in text for word in REFUND_KEYWORDS)

    if account_type == "Credit":
        if direction == "credit":
            if keyword_hit:
                return Classification(True, "payment_keyword")
            return Classification(False, "", "possible refund or payment; verify")
        return Classification(keyword_hit, "payment_keyword" if keyword_hit else "")
    # Bank accounts: debits are payments out, credits are deposits,
    # except vendor refunds, which are negative expenses.
    if direction == "credit":
        if refund_hit:
            return Classification(False, "", "possible refund; verify")
        return Classification(True, "deposit")
    return Classification(keyword_hit, "payment_keyword" if keyword_hit else "")


def list_keywords(conn: sqlite3.Connection, client_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT id, client_id, keyword FROM payment_keywords "
        "WHERE client_id IS NULL OR client_id = ? ORDER BY keyword",
        (client_id,),
    ).fetchall()


def add_keyword(conn: sqlite3.Connection, client_id: int, keyword: str) -> int:
    get_client(conn, client_id)
    cleaned = normalize_text(keyword)
    if not cleaned:
        raise ValidationError("Keyword is required.")
    if len(cleaned) > 60:
        raise ValidationError("Keyword must be 60 characters or fewer.")
    existing = conn.execute(
        "SELECT 1 FROM payment_keywords WHERE client_id = ? AND keyword = ?",
        (client_id, cleaned),
    ).fetchone()
    if existing is not None:
        raise ValidationError(f"Keyword '{cleaned}' already exists for this client.")
    with conn:
        cursor = conn.execute(
            "INSERT INTO payment_keywords (client_id, keyword) VALUES (?, ?)",
            (client_id, cleaned),
        )
    return cursor.lastrowid


def remove_keyword(conn: sqlite3.Connection, client_id: int, keyword_id: int) -> None:
    with conn:
        cursor = conn.execute(
            "DELETE FROM payment_keywords WHERE id = ? AND client_id = ?",
            (keyword_id, client_id),
        )
    if cursor.rowcount == 0:
        raise NotFoundError("Keyword not found.")


def review_counts(conn: sqlite3.Connection, statement_id: int) -> dict[str, int]:
    def count(where: str) -> int:
        return conn.execute(
            f"SELECT COUNT(*) FROM transactions WHERE statement_id = ? AND {where}",
            (statement_id,),
        ).fetchone()[0]

    return {
        "all": count("1 = 1"),
        "unmatched": count("excluded = 0 AND (vendor_id IS NULL OR expense_account_id IS NULL)"),
        "review": count(
            "excluded = 0 AND (low_confidence = 1 OR match_notes != '' "
            "OR vendor_id IS NULL OR expense_account_id IS NULL)"
        ),
        "excluded": count("excluded = 1"),
    }


def list_review_transactions(
    conn: sqlite3.Connection, client_id: int, statement_id: int, view: str = "all"
) -> list[sqlite3.Row]:
    get_statement(conn, client_id, statement_id)
    clauses = "t.statement_id = ?"
    if view == "unmatched":
        clauses += " AND t.excluded = 0 AND (t.vendor_id IS NULL OR t.expense_account_id IS NULL)"
    elif view == "review":
        clauses += (
            " AND t.excluded = 0 AND (t.low_confidence = 1 OR t.match_notes != '' "
            "OR t.vendor_id IS NULL OR t.expense_account_id IS NULL)"
        )
    elif view == "excluded":
        clauses += " AND t.excluded = 1"
    return conn.execute(
        "SELECT t.*, v.name AS vendor_name, e.name AS expense_name, p.source AS period_source "
        "FROM transactions t "
        "LEFT JOIN vendors v ON v.id = t.vendor_id "
        "LEFT JOIN expense_accounts e ON e.id = t.expense_account_id "
        "JOIN statement_periods p ON p.id = t.period_id "
        f"WHERE {clauses} ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()


def match_statement(
    conn: sqlite3.Connection,
    statement_id: int,
    embedder: EmbeddingClient | None = None,
) -> None:
    statement = get_statement(conn, _statement_client(conn, statement_id), statement_id)
    client_id = statement.client_id
    account_type = _account_type(conn, statement_id)
    keywords = [row["keyword"] for row in list_keywords(conn, client_id)]
    vendors = vendors_service.list_vendors(conn, client_id)
    expense_accounts = _active_expense_accounts(conn, client_id)
    aliases_by_vendor = {
        vendor.id: [a.alias for a in vendors_service.list_aliases(conn, client_id, vendor.id)]
        for vendor in vendors
    }

    rows = conn.execute(
        "SELECT t.id, t.description, t.direction, t.payee, t.vendor_id, t.expense_account_id, "
        "t.vendor_source, t.expense_source, t.exclude_reason, p.source AS period_source "
        "FROM transactions t JOIN statement_periods p ON p.id = t.period_id "
        "WHERE t.statement_id = ? ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()

    cache = _EmbeddingCache(conn, client_id, embedder)
    updates: list[tuple] = []

    for row in rows:
        is_cheque = row["period_source"] == "cheque" or bool(row["payee"])
        manual_excluded = row["exclude_reason"] == "manual"
        manual_included = (
            row["exclude_reason"] == "manual_include"
            or row["vendor_source"] == "manual"
            or row["expense_source"] == "manual"
        )
        excluded = False
        reason = row["exclude_reason"]
        notes: list[str] = []
        if not manual_excluded and not manual_included:
            result = classify(
                account_type=account_type,
                direction=row["direction"],
                description=row["description"],
                payee=row["payee"],
                is_cheque=is_cheque,
                keywords=keywords,
            )
            excluded, reason = result.excluded, result.reason
            if result.note:
                notes.append(result.note)
        elif manual_excluded:
            excluded = True
        else:
            excluded = False
            reason = "manual_include"

        vendor_id = row["vendor_id"] if row["vendor_source"] == "manual" else None
        vendor_source = row["vendor_source"] if row["vendor_source"] == "manual" else ""
        score = None
        expense_id = row["expense_account_id"] if row["expense_source"] == "manual" else None
        expense_source = row["expense_source"] if row["expense_source"] == "manual" else ""

        text = normalize_text(row["description"] or row["payee"])
        ruled = None
        if vendor_id is None and not manual_excluded and not manual_included:
            ruled = _rule_vendor(text, row["payee"], vendors, aliases_by_vendor)
        if excluded and reason == "deposit" and ruled is not None:
            excluded, reason = False, ""
            notes.append("vendor refund; verify")

        if not excluded:
            if ruled is not None:
                vendor_id, vendor_source = ruled, "alias"
            if vendor_id is not None and expense_id is None and expense_source != "manual":
                default_id = next(
                    (v.default_expense_account_id for v in vendors if v.id == vendor_id), None
                )
                if default_id is not None and any(e["id"] == default_id for e in expense_accounts):
                    expense_id, expense_source = default_id, "vendor_default"

        updates.append(
            [row["id"], vendor_id, expense_id, vendor_source, expense_source, score,
             int(excluded), reason, "; ".join(notes), False]
        )

    if embedder is not None:
        _embed_pass(conn, cache, updates, rows, vendors, aliases_by_vendor, expense_accounts)

    with conn:
        conn.executemany(
            "UPDATE transactions SET vendor_id = ?, expense_account_id = ?, vendor_source = ?, "
            "expense_source = ?, match_score = ?, excluded = ?, exclude_reason = ?, "
            "match_notes = ? WHERE id = ?",
            [
                (u[1], u[2], u[3], u[4], u[5], u[6], u[7], u[8], u[0])
                for u in updates
            ],
        )


def _embed_pass(conn, cache, updates, rows, vendors, aliases_by_vendor, expense_accounts) -> None:
    by_id = {row["id"]: row for row in rows}
    vendor_candidates: list[tuple[int, list[float]]] = []
    vendor_texts: list[tuple[int, str]] = []
    for vendor in vendors:
        vendor_texts.append((vendor.id, vendor.name))
        for alias in aliases_by_vendor.get(vendor.id, []):
            vendor_texts.append((vendor.id, alias))
    vendor_vectors = cache.vectors("vendor", vendor_texts)
    for vendor_id, text in vendor_texts:
        vector = vendor_vectors.get((vendor_id, text))
        if vector is not None:
            vendor_candidates.append((vendor_id, vector))

    expense_vectors = cache.vectors(
        "expense_account", [(e["id"], e["name"]) for e in expense_accounts]
    )
    expense_candidates = [
        (e["id"], expense_vectors[(e["id"], e["name"])])
        for e in expense_accounts
        if (e["id"], e["name"]) in expense_vectors
    ]

    needed = [u for u in updates if not u[6] and u[1] is None and u[3] != "manual"]
    if needed and vendor_candidates:
        texts = {u[0]: normalize_text(by_id[u[0]]["description"] or by_id[u[0]]["payee"]) for u in needed}
        vectors = cache.embed_texts(list(texts.values()))
        vectors_by_text = dict(zip(texts.values(), vectors, strict=True))
        for update in needed:
            best = best_match(vectors_by_text[texts[update[0]]], vendor_candidates)
            if best is not None and best[1] >= VENDOR_GUESS_FLOOR:
                update[1], update[3], update[5] = best[0], "embedding", best[1]
                if best[1] < VENDOR_CONFIDENT:
                    update[8] = (update[8] + "; " if update[8] else "") + "vendor guessed; verify"

    expense_needed = [
        u for u in updates if not u[6] and u[2] is None and u[4] != "manual"
    ]
    if expense_needed and expense_candidates:
        texts = {
            u[0]: normalize_text(by_id[u[0]]["description"] or by_id[u[0]]["payee"])
            for u in expense_needed
        }
        usable = {tid: text for tid, text in texts.items() if text}
        if usable:
            vectors = cache.embed_texts(list(usable.values()))
            by_text = dict(zip(usable.values(), vectors, strict=True))
            for update in expense_needed:
                text = texts[update[0]]
                if not text:
                    continue
                best = best_match(by_text[text], expense_candidates)
                if best is not None and best[1] >= EXPENSE_GUESS_FLOOR:
                    update[2], update[4] = best[0], "embedding"
                    if best[1] < EXPENSE_CONFIDENT:
                        update[8] = (update[8] + "; " if update[8] else "") + "expense account guessed; verify"


def assign_transaction(
    conn: sqlite3.Connection,
    client_id: int,
    statement_id: int,
    transaction_id: int,
    vendor_id: int | None,
    expense_account_id: int | None,
    included: bool,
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

    with conn:
        conn.execute(
            "UPDATE transactions SET vendor_id = ?, expense_account_id = ?, "
            "vendor_source = ?, expense_source = ?, match_score = NULL, excluded = ?, "
            "exclude_reason = ?, match_notes = '' WHERE id = ?",
            (
                vendor_id,
                expense_account_id,
                "manual" if vendor_id is not None else "",
                "manual" if expense_account_id is not None else "",
                int(not included),
                "manual" if not included else "manual_include",
                transaction_id,
            ),
        )

    if vendor_id is not None and included:
        _learn_alias(conn, client_id, statement_id, vendor_id, row)
        _propagate_manual(conn, client_id, vendor_id, expense_account_id, row)


def _learn_alias(conn, client_id, statement_id, vendor_id, row) -> None:
    text = normalize_text(row["description"] or row["payee"])[:100]
    if not text:
        return
    try:
        vendors_service.add_alias(conn, client_id, vendor_id, text)
    except ValidationError:
        return  # already an alias, or owned by another vendor


def _propagate_manual(conn, client_id, vendor_id, expense_account_id, source_row) -> None:
    """Apply a manual vendor (and expense, when chosen) to every other included
    transaction for this client whose base description matches."""
    target = base_signature(source_row["description"], source_row["payee"])
    if len(target) < 6:
        return
    rows = conn.execute(
        "SELECT t.id, t.description, t.payee FROM transactions t "
        "JOIN statements s ON s.id = t.statement_id "
        "WHERE s.client_id = ? AND t.id != ? AND t.excluded = 0 "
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


def _rule_vendor(text, payee, vendors, aliases_by_vendor):
    payee_norm = normalize_text(payee)
    if payee_norm:
        for vendor in vendors:
            if normalize_text(vendor.name) == payee_norm:
                return vendor.id
            if payee_norm in {normalize_text(a) for a in aliases_by_vendor.get(vendor.id, [])}:
                return vendor.id
    best: tuple[int, int] | None = None  # (vendor id, alias length)
    text_signature = base_signature(text)
    for vendor in vendors:
        candidates = [normalize_text(vendor.name)] + [
            normalize_text(a) for a in aliases_by_vendor.get(vendor.id, [])
        ]
        for candidate in candidates:
            if not candidate:
                continue
            if candidate in text or (
                text_signature and base_signature(candidate) == text_signature
            ):
                if best is None or len(candidate) > best[1]:
                    best = (vendor.id, len(candidate))
    return best[0] if best else None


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
