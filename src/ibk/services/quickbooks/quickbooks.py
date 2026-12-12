from __future__ import annotations

import difflib
import sqlite3
import uuid
from pathlib import Path

from ibk.services import clients as clients_service
from ibk.services import customers as customers_service
from ibk.services import taxes as taxes_service
from ibk.services import transaction_lists as lists_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import NotFoundError, ValidationError, get_client
from ibk.services.exports import split_tax_amounts
from ibk.services.quickbooks.iif import TxnBlock, parse_iif, render_iif
from ibk.services.statements import get_statement

LINK_KINDS = (
    "expense_account",
    "account",
    "vendor",
    "customer",
    "payment_method",
    "tax_item",
    "tax_code",
    "class",
    "special",
)
SPECIAL_ROLES = (
    "accounts_receivable",
    "accounts_payable",
    "undeposited_funds",
    "gst_hst_payable",
    "tax_vendor",
)
_ENTITY_TABLES = {
    "expense_account": "expense_accounts",
    "account": "accounts",
    "vendor": "vendors",
    "customer": "customers",
    "payment_method": "payment_methods",
}


def get_date_format(conn, client_id) -> str:
    get_client(conn, client_id)
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO qb_settings (client_id, date_format) VALUES (?, 'YYYY-MM-DD')",
            (client_id,),
        )
    row = conn.execute(
        "SELECT date_format FROM qb_settings WHERE client_id = ?", (client_id,)
    ).fetchone()
    return row["date_format"]


def set_date_format(conn, client_id, date_format) -> None:
    get_client(conn, client_id)
    if date_format not in ("MM/DD/YYYY", "DD/MM/YYYY", "YYYY-MM-DD"):
        raise ValidationError("Choose a valid QuickBooks date format.")
    with conn:
        conn.execute(
            "INSERT INTO qb_settings (client_id, date_format) VALUES (?, ?) "
            "ON CONFLICT (client_id) DO UPDATE SET date_format = excluded.date_format",
            (client_id, date_format),
        )


def list_links(conn, client_id) -> list[sqlite3.Row]:
    get_client(conn, client_id)
    return conn.execute(
        "SELECT * FROM qb_links WHERE client_id = ? ORDER BY entity_kind, role, qb_name",
        (client_id,),
    ).fetchall()


def find_link(conn, client_id, entity_kind, entity_id=None, role=""):
    return conn.execute(
        "SELECT * FROM qb_links WHERE client_id = ? AND entity_kind = ? "
        "AND COALESCE(entity_id, -1) = ? AND role = ?",
        (client_id, entity_kind, entity_id if entity_id is not None else -1, role),
    ).fetchone()


def find_special(conn, client_id, role):
    return find_link(conn, client_id, "special", None, role)


def _upsert_link_row(conn, client_id, entity_kind, entity_id, qb_name, qb_refnum="", qb_type="", qb_number="", role=""):
    """Insert/update the link for one IBK record. Several IBK records may
    share a QuickBooks name, so matching is by the entity key only and a
    link row is never moved between records. Caller owns the transaction
    (no commit here)."""
    entity_key = entity_id if entity_id is not None else -1
    target = conn.execute(
        "SELECT id FROM qb_links WHERE client_id = ? AND entity_kind = ? "
        "AND COALESCE(entity_id, -1) = ? AND role = ?",
        (client_id, entity_kind, entity_key, role),
    ).fetchone()
    if target is not None:
        conn.execute(
            "UPDATE qb_links SET entity_id = ?, qb_name = ?, qb_refnum = ?, qb_type = ?, "
            "qb_number = ?, updated_at = datetime('now') WHERE id = ?",
            (entity_id, qb_name, qb_refnum, qb_type, qb_number, target["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO qb_links (client_id, entity_kind, entity_id, qb_name, qb_refnum, qb_type, qb_number, role) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (client_id, entity_kind, entity_id, qb_name, qb_refnum, qb_type, qb_number, role),
        )


def upsert_link(conn, client_id, entity_kind, entity_id, qb_name, qb_refnum="", qb_type="", qb_number="", role=""):
    get_client(conn, client_id)
    if entity_kind not in LINK_KINDS:
        raise ValidationError("Choose a valid QuickBooks link type.")
    qb_name = (qb_name or "").strip()
    if not qb_name:
        raise ValidationError("QuickBooks name is required.")
    if entity_kind in _ENTITY_TABLES and entity_id is not None:
        table = _ENTITY_TABLES[entity_kind]
        row = conn.execute(
            f"SELECT id FROM {table} WHERE id = ? AND client_id = ?", (entity_id, client_id)
        ).fetchone()
        if row is None:
            raise NotFoundError("Linked record not found.")
    with conn:
        _upsert_link_row(
            conn, client_id, entity_kind, entity_id, qb_name,
            qb_refnum, qb_type, qb_number, role,
        )


def delete_link(conn, client_id, link_id) -> None:
    with conn:
        cursor = conn.execute(
            "DELETE FROM qb_links WHERE id = ? AND client_id = ?", (link_id, client_id)
        )
    if cursor.rowcount == 0:
        raise NotFoundError("Link not found.")


ENTITY_LINK_KINDS = {
    "expense_account": ("expense_accounts", "Expense account", "expense account"),
    "account": ("accounts", "Account", "account"),
    "vendor": ("vendors", "Vendor", "vendor"),
    "customer": ("customers", "Customer", "customer"),
    "payment_method": ("payment_methods", "Payment method", "payment method"),
}


def _imported_rows(doc, kind):
    if kind == "vendor":
        return doc.sections.get("VEND", [])
    if kind == "customer":
        return doc.sections.get("CUST", [])
    if kind == "payment_method":
        return doc.sections.get("PAYMETH", [])
    types = ("EXP", "COGS") if kind == "expense_account" else ("BANK", "CCARD")
    return [r for r in doc.sections.get("ACCNT", []) if r.get("ACCNTTYPE") in types]


def imported_entities(conn, upload_dir: Path, client_id, kind: str) -> list[dict]:
    get_client(conn, client_id)
    found: dict[str, dict] = {}
    for batch in list_imports(conn, client_id):
        path = import_path(upload_dir, batch["stored_path"])
        if not path.exists():
            continue
        doc = parse_iif(path.read_bytes())
        for r in _imported_rows(doc, kind):
            name = (r.get("NAME") or "").strip()
            if not name:
                continue
            if r.get("HIDDEN") == "Y" or (r.get("DELCOUNT") and r.get("DELCOUNT") != "0"):
                continue
            found.setdefault(
                name.lower(),
                {
                    "name": name,
                    "refnum": r.get("REFNUM", ""),
                    "type": r.get("ACCNTTYPE", ""),
                    "number": r.get("ACCNUM", ""),
                },
            )
    return sorted(found.values(), key=lambda entity: entity["name"].lower())


def imported_purchase_items(conn, upload_dir: Path, client_id) -> list[dict]:
    get_client(conn, client_id)
    found: dict[str, dict] = {}
    for batch in list_imports(conn, client_id):
        path = import_path(upload_dir, batch["stored_path"])
        if not path.exists():
            continue
        doc = parse_iif(path.read_bytes())
        for r in doc.sections.get("INVITEM", []):
            name = (r.get("NAME") or "").strip()
            if r.get("INVITEMTYPE") != "COMPTAX" or r.get("HIDDEN") == "Y" or not name:
                continue
            if "purchase" not in name.lower():
                continue
            price_raw = r.get("PRICE", "")
            try:
                rate_e4 = taxes_service.parse_rate_percent(price_raw) if price_raw else None
            except ValidationError:
                rate_e4 = None
            found.setdefault(
                name.lower(),
                {
                    "name": name,
                    "refnum": r.get("REFNUM", ""),
                    "price": price_raw,
                    "rate_e4": rate_e4,
                    "account": r.get("ACCNT", ""),
                },
            )
    return sorted(found.values(), key=lambda item: item["name"].lower())


def purchase_item_links(conn, client_id) -> dict[int, str]:
    rows = conn.execute(
        "SELECT entity_id, qb_name FROM qb_links WHERE client_id = ? "
        "AND entity_kind = 'tax_item' AND role = 'purchase' AND entity_id IS NOT NULL",
        (client_id,),
    ).fetchall()
    return {row["entity_id"]: row["qb_name"] for row in rows}


def check_purchase_item_link(conn, upload_dir: Path, client_id, tax_id, item_name) -> None:
    item_name = (item_name or "").strip()
    if not item_name:
        return
    try:
        tax = taxes_service.get_tax(conn, client_id, tax_id)
    except NotFoundError:
        raise ValidationError("Choose a valid HST/GST tax.")
    item = next(
        (i for i in imported_purchase_items(conn, upload_dir, client_id)
         if i["name"].lower() == item_name.lower()),
        None,
    )
    if item is None:
        raise ValidationError("Choose a QuickBooks purchase tax item from the imported lists.")
    if tax.kind != "hst_gst" or item["rate_e4"] is None or tax.rate_e4 != item["rate_e4"]:
        raise ValidationError(
            "A purchase tax item can only be assigned to an HST/GST tax with the same rate."
        )


def set_purchase_item_link(conn, upload_dir: Path, client_id, tax_id, item_name) -> None:
    check_purchase_item_link(conn, upload_dir, client_id, tax_id, item_name)
    item_name = (item_name or "").strip()
    current = find_link(conn, client_id, "tax_item", tax_id, "purchase")
    if not item_name:
        if current is not None:
            delete_link(conn, client_id, current["id"])
        return
    if current is not None and current["qb_name"].lower() == item_name.lower():
        return
    item = next(
        i for i in imported_purchase_items(conn, upload_dir, client_id)
        if i["name"].lower() == item_name.lower()
    )
    upsert_link(
        conn, client_id, "tax_item", tax_id, item["name"],
        item["refnum"], "COMPTAX", item["price"], "purchase",
    )


def entity_links(conn, client_id, kind: str) -> dict[int, str]:
    rows = conn.execute(
        "SELECT entity_id, qb_name FROM qb_links WHERE client_id = ? "
        "AND entity_kind = ? AND role = '' AND entity_id IS NOT NULL",
        (client_id, kind),
    ).fetchall()
    return {row["entity_id"]: row["qb_name"] for row in rows}


def link_view(conn, upload_dir: Path, client_id, kind: str, entity_ids) -> dict:
    names = [e["name"] for e in imported_entities(conn, upload_dir, client_id, kind)]
    links = entity_links(conn, client_id, kind)
    table = ENTITY_LINK_KINDS[kind][0]
    used_by: dict[str, list[tuple]] = {}
    for row in conn.execute(
        f"SELECT q.entity_id AS entity_id, q.qb_name AS qb_name, e.name AS entity_name "
        f"FROM qb_links q JOIN {table} e ON e.id = q.entity_id AND e.client_id = ? "
        "WHERE q.client_id = ? AND q.entity_kind = ? AND q.role = '' AND q.entity_id IS NOT NULL "
        "ORDER BY e.name COLLATE NOCASE",
        (client_id, client_id, kind),
    ).fetchall():
        used_by.setdefault(row["qb_name"].lower(), []).append((row["entity_id"], row["entity_name"]))
    lowered = {n.lower() for n in names}
    options = {}
    for entity_id in entity_ids:
        current = links.get(entity_id)
        choices = list(names)
        if current and current.lower() not in lowered:
            choices.append(current)

        def option(name):
            others = [n for eid, n in used_by.get(name.lower(), []) if eid != entity_id]
            return {"name": name, "used_by": ", ".join(others)}

        options[entity_id] = [option(n) for n in sorted(choices, key=str.lower)]
    return {"links": links, "options": options, "imported": bool(names)}


def check_entity_link(conn, upload_dir: Path, client_id, kind: str, entity_id, qb_name) -> None:
    qb_name = (qb_name or "").strip()
    if not qb_name:
        return
    label = ENTITY_LINK_KINDS[kind][2]
    current = find_link(conn, client_id, kind, entity_id)
    if current is not None and current["qb_name"].lower() == qb_name.lower():
        return
    imported = {e["name"].lower() for e in imported_entities(conn, upload_dir, client_id, kind)}
    if qb_name.lower() not in imported:
        raise ValidationError(f"Choose a QuickBooks {label} from the imported lists.")


def set_entity_link(conn, upload_dir: Path, client_id, kind: str, entity_id, qb_name) -> None:
    check_entity_link(conn, upload_dir, client_id, kind, entity_id, qb_name)
    qb_name = (qb_name or "").strip()
    current = find_link(conn, client_id, kind, entity_id)
    if not qb_name:
        if current is not None:
            delete_link(conn, client_id, current["id"])
        return
    if current is not None and current["qb_name"].lower() == qb_name.lower():
        return
    entity = next(
        e for e in imported_entities(conn, upload_dir, client_id, kind)
        if e["name"].lower() == qb_name.lower()
    )
    upsert_link(
        conn, client_id, kind, entity_id,
        entity["name"], entity["refnum"], entity["type"], entity["number"],
    )


def unlinked_entities(conn, client_id, statement_id) -> list[dict]:
    statement = conn.execute(
        "SELECT account_id FROM statements WHERE id = ? AND client_id = ?",
        (statement_id, client_id),
    ).fetchone()
    if statement is None:
        return []
    needed = [("account", statement["account_id"])]
    rows = conn.execute(
        "SELECT txn_type, direction, vendor_id, expense_account_id, customer_id, payment_method_id, from_account_id "
        "FROM transactions WHERE statement_id = ? AND excluded = 0",
        (statement_id,),
    ).fetchall()
    for row in rows:
        if row["txn_type"] == "expense":
            needed.append(("vendor", row["vendor_id"]))
            needed.append(("expense_account", row["expense_account_id"]))
            if row["direction"] == "debit":
                needed.append(("payment_method", row["payment_method_id"]))
        elif row["txn_type"] == "receivable":
            needed.append(("customer", row["customer_id"]))
            needed.append(("payment_method", row["payment_method_id"]))
        elif row["txn_type"] == "payment":
            needed.append(("account", row["from_account_id"]))
    missing, seen = [], set()
    for kind, entity_id in needed:
        if entity_id is None or (kind, entity_id) in seen:
            continue
        seen.add((kind, entity_id))
        if find_link(conn, client_id, kind, entity_id) is not None:
            continue
        table, label, _ = ENTITY_LINK_KINDS[kind]
        row = conn.execute(
            f"SELECT name FROM {table} WHERE id = ? AND client_id = ?", (entity_id, client_id)
        ).fetchone()
        if row is not None:
            missing.append({"kind": kind, "label": label, "name": row["name"], "id": entity_id})
    return sorted(missing, key=lambda m: (m["label"], m["name"].lower()))


def missing_qb_links(conn, client_id, statement_id) -> dict:
    """Everything that would stop a QuickBooks export of this statement,
    grouped for display: unlinked records and special accounts, plus
    counts of rows with no matched record at all."""
    missing = [
        f"{m['label']}: {m['name']}"
        for m in unlinked_entities(conn, client_id, statement_id)
    ]
    usage = conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE statement_id = ? AND excluded = 0 "
        "AND txn_type = 'receivable'",
        (statement_id,),
    ).fetchone()
    if usage["n"]:
        if not find_special(conn, client_id, "undeposited_funds"):
            missing.append("Undeposited Funds account")
        if not find_special(conn, client_id, "accounts_receivable"):
            missing.append("Accounts Receivable account")
    purchases = conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE statement_id = ? AND excluded = 0 "
        "AND txn_type = 'expense' AND direction = 'debit'",
        (statement_id,),
    ).fetchone()
    if purchases["n"]:
        if not find_special(conn, client_id, "accounts_payable"):
            missing.append("Accounts Payable account")
        pass
    taxed = conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE statement_id = ? AND excluded = 0 "
        "AND txn_type = 'expense' AND hst_gst_tax_id IS NOT NULL",
        (statement_id,),
    ).fetchone()
    if taxed["n"] and not find_special(conn, client_id, "gst_hst_payable"):
        missing.append("HST/GST account")
    taxed_debit = conn.execute(
        "SELECT COUNT(*) AS n FROM transactions WHERE statement_id = ? AND excluded = 0 "
        "AND txn_type = 'expense' AND direction = 'debit' AND hst_gst_tax_id IS NOT NULL",
        (statement_id,),
    ).fetchone()
    if taxed_debit["n"]:
        if not find_special(conn, client_id, "tax_vendor"):
            missing.append("Tax vendor")
        for tax_row in conn.execute(
            "SELECT DISTINCT ht.id AS id, ht.name AS name FROM transactions t "
            "JOIN taxes ht ON ht.id = t.hst_gst_tax_id "
            "WHERE t.statement_id = ? AND t.excluded = 0 AND t.txn_type = 'expense' "
            "AND t.direction = 'debit'",
            (statement_id,),
        ).fetchall():
            if not find_link(conn, client_id, "tax_item", tax_row["id"], "purchase"):
                missing.append(f"HST/GST purchase tax item: {tax_row['name']}")
    unassigned = []
    for label, where in (
        ("expense account", "txn_type = 'expense' AND expense_account_id IS NULL"),
        ("vendor", "txn_type = 'expense' AND vendor_id IS NULL"),
        ("customer", "txn_type = 'receivable' AND customer_id IS NULL"),
        ("expense payment method", "txn_type = 'expense' AND direction = 'debit' AND payment_method_id IS NULL"),
        ("payment method", "txn_type = 'receivable' AND payment_method_id IS NULL"),
        ("from account", "txn_type = 'payment' AND from_account_id IS NULL"),
    ):
        n = conn.execute(
            f"SELECT COUNT(*) AS n FROM transactions WHERE statement_id = ? "
            f"AND excluded = 0 AND {where}",
            (statement_id,),
        ).fetchone()["n"]
        if n:
            noun = "transaction" if n == 1 else "transactions"
            unassigned.append(f"{n} {noun} with no {label} matched")
    return {
        "missing": missing,
        "unassigned": unassigned,
        "payment_method_missing": any(m.startswith("Payment method:") for m in missing),
    }


def _infer_date_format(doc) -> str | None:
    """Detect MM/DD vs DD/MM from dated rows: a component over 12 can
    only be the day. ISO dates (2026-12-24) give no evidence."""
    evidence = set()
    candidates = [row.get("DATE", "") for row in doc.sections.get("HDR", [])]
    for block in doc.transactions:
        candidates.append(block["trns"].get("DATE", ""))
    for value in candidates:
        parts = (value or "").strip().split("/")
        if len(parts) != 3 or not all(p.isdigit() for p in parts):
            continue
        first, second = int(parts[0]), int(parts[1])
        if first > 12 and second <= 12:
            evidence.add("DD/MM/YYYY")
        elif second > 12 and first <= 12:
            evidence.add("MM/DD/YYYY")
    return evidence.pop() if len(evidence) == 1 else None


def store_import(conn, upload_dir: Path, client_id: int, filename: str, data: bytes) -> int:
    get_client(conn, client_id)
    doc = parse_iif(data)
    inferred = _infer_date_format(doc)
    if inferred:
        set_date_format(conn, client_id, inferred)
    if not any(doc.sections.get(name) for name in ("ACCNT", "CUST", "VEND", "PAYMETH")):
        if inferred:
            raise ValidationError(
                f"Detected QuickBooks date format {inferred} from that file and saved it. "
                "Upload a lists file to import QuickBooks data."
            )
        raise ValidationError("No QuickBooks lists found in that file.")
    directory = upload_dir / "qb-imports" / str(client_id)
    directory.mkdir(parents=True, exist_ok=True)
    stored_path = f"{client_id}/{uuid.uuid4().hex}.iif"
    (upload_dir / "qb-imports" / stored_path).write_bytes(data)
    safe_name = Path(filename).name or "quickbooks.iif"
    with conn:
        cursor = conn.execute(
            "INSERT INTO qb_imports (client_id, filename, stored_path) VALUES (?, ?, ?)",
            (client_id, safe_name, stored_path),
        )
    return cursor.lastrowid


def get_import(conn, client_id, import_id):
    row = conn.execute(
        "SELECT * FROM qb_imports WHERE id = ? AND client_id = ?", (import_id, client_id)
    ).fetchone()
    if row is None:
        raise NotFoundError("QuickBooks import not found.")
    return row


def list_imports(conn, client_id):
    get_client(conn, client_id)
    return conn.execute(
        "SELECT * FROM qb_imports WHERE client_id = ? ORDER BY id DESC", (client_id,)
    ).fetchall()


def import_path(upload_dir: Path, stored_path: str) -> Path:
    base = (upload_dir / "qb-imports").resolve()
    path = (base / stored_path).resolve()
    if base not in path.parents:
        raise NotFoundError("Import file not found.")
    return path


def _suggest(name, candidates):
    """candidates: list of (id, name). Exact CI match, else fuzzy >= 0.8."""
    lowered = name.strip().lower()
    for cand_id, cand_name in candidates:
        if cand_name.strip().lower() == lowered:
            return cand_id
    best_id, best_ratio = None, 0.0
    for cand_id, cand_name in candidates:
        ratio = difflib.SequenceMatcher(None, lowered, cand_name.strip().lower()).ratio()
        if ratio > best_ratio:
            best_id, best_ratio = cand_id, ratio
    return best_id if best_ratio >= 0.8 else None


def build_preview(conn, client_id, data: bytes) -> dict:
    doc = parse_iif(data)
    expenses = [(e.id, e.name) for e in clients_service.list_expense_accounts(conn, client_id, include_archived=True)]
    accounts = [(a.id, a.name) for a in clients_service.list_accounts(conn, client_id, include_archived=True)]
    vendors = [(v.id, v.name) for v in vendors_service.list_vendors(conn, client_id, include_archived=True)]
    customers = [(c.id, c.name) for c in customers_service.list_customers(conn, client_id, include_archived=True)]
    methods = [(m.id, m.name) for m in lists_service.list_items(conn, client_id, "payment_method", include_archived=True)]

    def account_suggestion(row):
        if row.get("ACCNTTYPE") in ("EXP", "COGS"):
            found = _suggest(row.get("NAME", ""), expenses)
            return ("expense_account", found) if found else ("create_expense", None)
        if row.get("ACCNTTYPE") in ("BANK", "CCARD"):
            found = _suggest(row.get("NAME", ""), accounts)
            return ("account", found) if found else ("skip", None)
        return ("skip", None)

    preview = {
        "warnings": doc.warnings,
        "accounts": [
            {
                "index": i,
                "name": r.get("NAME", ""),
                "type": r.get("ACCNTTYPE", ""),
                "number": r.get("ACCNUM", ""),
                "refnum": r.get("REFNUM", ""),
                "hidden": r.get("HIDDEN", ""),
                "delcount": r.get("DELCOUNT", ""),
                "banknum": r.get("BANKNUM", ""),
                "suggestion": account_suggestion(r),
            }
            for i, r in enumerate(doc.sections.get("ACCNT", []))
        ],
        "customers": [
            {
                "index": i,
                "name": r.get("NAME", ""),
                "hidden": r.get("HIDDEN", ""),
                "delcount": r.get("DELCOUNT", ""),
                "suggestion_id": _suggest(r.get("NAME", ""), customers),
            }
            for i, r in enumerate(doc.sections.get("CUST", []))
        ],
        "vendors": [
            {
                "index": i,
                "name": r.get("NAME", ""),
                "printas": r.get("PRINTAS", ""),
                "hidden": r.get("HIDDEN", ""),
                "delcount": r.get("DELCOUNT", ""),
                "suggestion_id": _suggest(r.get("NAME", ""), vendors),
            }
            for i, r in enumerate(doc.sections.get("VEND", []))
        ],
        "payment_methods": [
            {
                "index": i,
                "name": r.get("NAME", ""),
                "hidden": r.get("HIDDEN", ""),
                "suggestion_id": _suggest(r.get("NAME", ""), methods),
            }
            for i, r in enumerate(doc.sections.get("PAYMETH", []))
        ],
        "tax_items": [],
        "tax_codes": doc.sections.get("SALESTAXCODE", []),
        "classes": [r.get("NAME", "") for r in doc.sections.get("CLASS", [])],
    }
    all_taxes = taxes_service.list_taxes(conn, client_id, include_archived=True)
    for i, r in enumerate(doc.sections.get("INVITEM", [])):
        if r.get("INVITEMTYPE") != "COMPTAX" or r.get("HIDDEN") == "Y":
            continue
        name = r.get("NAME", "")
        if "purchase" not in name.lower():
            continue
        price_raw = r.get("PRICE", "")
        rate_e4 = None
        try:
            rate_e4 = taxes_service.parse_rate_percent(price_raw) if price_raw else None
        except ValidationError:
            rate_e4 = None
        suggestion_id = None
        if rate_e4 is not None:
            for tax in all_taxes:
                if tax.kind == "hst_gst" and tax.rate_e4 == rate_e4:
                    suggestion_id = tax.id
                    break
        preview["tax_items"].append(
            {
                "index": i,
                "name": name,
                "price": price_raw,
                "rate_e4": rate_e4,
                "account": r.get("ACCNT", ""),
                "taxvend": r.get("TAXVEND", ""),
                "refnum": r.get("REFNUM", ""),
                "suggestion_id": suggestion_id,
            }
        )
    return preview


def _find_by_name(conn, table, client_id, name):
    return conn.execute(
        f"SELECT id, archived FROM {table} WHERE client_id = ? AND name = ? COLLATE NOCASE ORDER BY id",
        (client_id, name),
    ).fetchone()


def _qb_tax_for_item(conn, client_id, row, item_rate) -> int:
    """Reuse/create the IBK tax for an imported purchase tax item, named
    "<item> (QB)" so imported taxes are recognizable in dropdowns."""
    name = f"{(row.get('NAME', '') or '').strip()} (QB)"
    existing = conn.execute(
        "SELECT id, archived FROM taxes WHERE client_id = ? AND name = ? COLLATE NOCASE "
        "ORDER BY id LIMIT 1",
        (client_id, name),
    ).fetchone()
    if existing is not None:
        if existing["archived"]:
            conn.execute("UPDATE taxes SET archived = 0 WHERE id = ?", (existing["id"],))
        return existing["id"]
    return taxes_service.create_tax(conn, client_id, "hst_gst", name, taxes_service.format_rate(item_rate))


def apply_import(conn, upload_dir: Path, client_id: int, import_id: int, selections: dict, specials: dict) -> sqlite3.Row:
    try:
        return _apply_import_inner(conn, upload_dir, client_id, import_id, selections, specials)
    except sqlite3.IntegrityError as exc:
        raise ValidationError(f"QuickBooks link conflict: {exc}") from exc


def _apply_import_inner(conn, upload_dir: Path, client_id: int, import_id: int, selections: dict, specials: dict) -> sqlite3.Row:
    batch = get_import(conn, client_id, import_id)
    if batch["status"] == "applied":
        raise ValidationError("This import has already been applied.")
    data = import_path(upload_dir, batch["stored_path"]).read_bytes()
    doc = parse_iif(data)
    created = linked = skipped = 0

    def choice(prefix, idx):
        return str(selections.get(f"{prefix}_{idx}", "skip")).strip()

    with conn:
        for i, r in enumerate(doc.sections.get("ACCNT", [])):
            value = choice("acc", i)
            if value == "skip" or r.get("DELCOUNT") in ("0",) and value == "skip":
                skipped += 1
                continue
            if r.get("DELCOUNT") and r.get("DELCOUNT") != "0":
                skipped += 1
                continue
            if value == "create_expense":
                existing = _find_by_name(conn, "expense_accounts", client_id, r["NAME"])
                if existing is not None:
                    entity_id = existing["id"]
                    if existing["archived"]:
                        conn.execute("UPDATE expense_accounts SET archived = 0 WHERE id = ?", (entity_id,))
                else:
                    entity_id = clients_service.create_expense_account(conn, client_id, r["NAME"])
                    created += 1
                kind = "expense_account"
            elif value.startswith("expense:"):
                kind, entity_id = "expense_account", int(value.split(":", 1)[1])
            elif value == "create_account":
                last4 = str(selections.get(f"acc_last4_{i}", "") or "").strip()
                if not (len(last4) == 4 and last4.isdigit()):
                    raise ValidationError(
                        f"Enter the last 4 digits for the new IBK account '{r.get('NAME', '')}'."
                    )
                existing = _find_by_name(conn, "accounts", client_id, r["NAME"])
                if existing is not None:
                    entity_id = existing["id"]
                    if existing["archived"]:
                        conn.execute("UPDATE accounts SET archived = 0 WHERE id = ?", (entity_id,))
                else:
                    entity_id = clients_service.create_account(
                        conn,
                        client_id,
                        r["NAME"],
                        "Bank" if r.get("ACCNTTYPE") == "BANK" else "Credit",
                        "CAD",
                        last4,
                    )
                    created += 1
                kind = "account"
            elif value.startswith("account:"):
                kind, entity_id = "account", int(value.split(":", 1)[1])
            else:
                skipped += 1
                continue
            _upsert_link_row(
                conn, client_id, kind, entity_id, r.get("NAME", ""),
                r.get("REFNUM", ""), r.get("ACCNTTYPE", ""), r.get("ACCNUM", ""),
            )
            linked += 1

        for i, r in enumerate(doc.sections.get("CUST", [])):
            if r.get("DELCOUNT") and r.get("DELCOUNT") != "0":
                skipped += 1
                continue
            value = choice("cust", i)
            if value == "skip":
                skipped += 1
                continue
            if value == "create":
                existing = _find_by_name(conn, "customers", client_id, r["NAME"])
                if existing is not None:
                    entity_id = existing["id"]
                else:
                    entity_id = customers_service.create_customer(conn, client_id, r["NAME"])
                    created += 1
            else:
                entity_id = int(value.split(":", 1)[1])
            _upsert_link_row(
                conn, client_id, "customer", entity_id, r.get("NAME", ""), r.get("REFNUM", "")
            )
            if r.get("HIDDEN") == "Y":
                conn.execute("UPDATE customers SET archived = 1 WHERE id = ?", (entity_id,))
            linked += 1

        for i, r in enumerate(doc.sections.get("VEND", [])):
            if r.get("DELCOUNT") and r.get("DELCOUNT") != "0":
                skipped += 1
                continue
            value = choice("vend", i)
            if value == "skip":
                skipped += 1
                continue
            if value == "create":
                existing = _find_by_name(conn, "vendors", client_id, r["NAME"])
                if existing is not None:
                    entity_id = existing["id"]
                else:
                    entity_id = vendors_service.create_vendor(conn, client_id, r["NAME"], None)
                    created += 1
            else:
                entity_id = int(value.split(":", 1)[1])
            _upsert_link_row(
                conn, client_id, "vendor", entity_id, r.get("NAME", ""), r.get("REFNUM", "")
            )
            printas = (r.get("PRINTAS") or "").strip()
            if printas and printas.lower() != r["NAME"].strip().lower():
                try:
                    vendors_service.add_alias(conn, client_id, entity_id, printas.upper())
                except ValidationError:
                    pass
            if r.get("HIDDEN") == "Y":
                conn.execute("UPDATE vendors SET archived = 1 WHERE id = ?", (entity_id,))
            linked += 1

        for i, r in enumerate(doc.sections.get("PAYMETH", [])):
            value = choice("paymeth", i)
            if value == "skip":
                skipped += 1
                continue
            if value == "create":
                existing = _find_by_name(conn, "payment_methods", client_id, r["NAME"])
                if existing is not None:
                    entity_id = existing["id"]
                else:
                    entity_id = lists_service.create_item(conn, client_id, "payment_method", r["NAME"])
                    created += 1
            else:
                entity_id = int(value.split(":", 1)[1])
            _upsert_link_row(
                conn, client_id, "payment_method", entity_id, r.get("NAME", ""), r.get("REFNUM", "")
            )
            if r.get("HIDDEN") == "Y":
                conn.execute("UPDATE payment_methods SET archived = 1 WHERE id = ?", (entity_id,))
            linked += 1

        for i, r in enumerate(doc.sections.get("INVITEM", [])):
            if r.get("INVITEMTYPE") != "COMPTAX" or r.get("HIDDEN") == "Y":
                continue
            if "purchase" not in (r.get("NAME", "")).lower():
                continue
            value = choice("taxitem", i)
            if value == "skip":
                skipped += 1
                continue
            price_raw = r.get("PRICE", "")
            try:
                item_rate = taxes_service.parse_rate_percent(price_raw) if price_raw else None
            except ValidationError:
                item_rate = None
            if value == "create_qb":
                if item_rate is None:
                    raise ValidationError(
                        f"Cannot create a tax from '{r.get('NAME', '')}' without a valid rate."
                    )
                tax_id = _qb_tax_for_item(conn, client_id, r, item_rate)
                created += 1
            elif value.startswith("tax:"):
                tax_id = int(value.split(":", 1)[1])
                tax = taxes_service.get_tax(conn, client_id, tax_id)
                if tax.kind != "hst_gst" or item_rate is None or tax.rate_e4 != item_rate:
                    raise ValidationError(
                        "A purchase tax item can only be assigned to an HST/GST tax with the same rate."
                    )
            else:
                skipped += 1
                continue
            _upsert_link_row(
                conn, client_id, "tax_item", tax_id, r.get("NAME", ""),
                r.get("REFNUM", ""), "COMPTAX", r.get("PRICE", ""), "purchase",
            )
            linked += 1

        for code_row in doc.sections.get("SALESTAXCODE", []):
            code = (code_row.get("CODE") or "").strip()
            if code:
                _upsert_link_row(
                    conn, client_id, "tax_code", None, code,
                    code_row.get("REFNUM", ""), "", "", f"code_{code}",
                )

        for r in doc.sections.get("CLASS", []):
            name = (r.get("NAME") or "").strip()
            if name:
                conn.execute(
                    "INSERT OR IGNORE INTO qb_links (client_id, entity_kind, entity_id, qb_name, qb_refnum) "
                    "VALUES (?, 'class', NULL, ?, ?)",
                    (client_id, name, r.get("REFNUM", "")),
                )

        for role, qb_name in specials.items():
            if role in SPECIAL_ROLES and qb_name:
                _upsert_link_row(
                    conn, client_id, "special", None, qb_name.strip(), "", "", "", role
                )

        conn.execute(
            "UPDATE qb_imports SET status = 'applied', created_count = ?, linked_count = ?, "
            "skipped_count = ?, applied_at = datetime('now') WHERE id = ?",
            (created, linked, skipped, import_id),
        )
    return get_import(conn, client_id, import_id)


def _link_name(conn, client_id, kind, entity_id, role=""):
    row = find_link(conn, client_id, kind, entity_id, role)
    return row["qb_name"] if row else None


def _special_name(conn, client_id, role):
    row = find_special(conn, client_id, role)
    return row["qb_name"] if row else None


def generate_blocks(conn, client_id, statement_id):
    statement = get_statement(conn, client_id, statement_id)
    account_type_row = conn.execute(
        "SELECT account_type, name FROM accounts WHERE id = ?",
        (statement.account_id,),
    ).fetchone()
    account_type = account_type_row["account_type"]
    rows = conn.execute(
        "SELECT t.*, ht.rate_e4 AS hst_rate FROM transactions t "
        "LEFT JOIN taxes ht ON ht.id = t.hst_gst_tax_id "
        "WHERE t.statement_id = ? AND t.excluded = 0 ORDER BY t.txn_date, t.id",
        (statement_id,),
    ).fetchall()
    missing: list[str] = []
    warnings: list[str] = []
    blocks: list[TxnBlock] = []

    def require_name(kind, entity_id, role, label):
        name = _link_name(conn, client_id, kind, entity_id, role) if entity_id else None
        if not name:
            missing.append(f"Link needed: {label}")
        return name or ""

    statement_account = require_name("account", statement.account_id, "", "statement account")
    hst_account = _special_name(conn, client_id, "gst_hst_payable") or ""
    tax_vendor = _special_name(conn, client_id, "tax_vendor") or ""
    ap_account = _special_name(conn, client_id, "accounts_payable") or ""

    for row in rows:
        memo = f"{row['description']} IBK#{row['id']}".strip()[:500]
        docnum = row["cheque_no"] or ""
        total = row["amount_cents"]
        direction = row["direction"]
        ttype = row["txn_type"]
        if ttype == "expense":
            vendor_name = ""
            if row["vendor_id"] is not None:
                vendor_name = require_name(
                    "vendor", row["vendor_id"], "", f"vendor for transaction {row['id']}"
                )
            exp_name = require_name(
                "expense_account",
                row["expense_account_id"],
                "",
                f"expense account for transaction {row['id']}",
            )
            subtotal, hst_amt = split_tax_amounts(total, row["hst_rate"])
            if direction == "debit":
                # Vendor purchase: a bill to the vendor (expense subtotal
                # plus the HST/GST input tax credit referencing the QB
                # purchase tax item), paid from the statement account by
                # bill payment carrying the account's payment method.
                if not ap_account:
                    missing.append("Link needed: Accounts Payable account")
                pay_method = (
                    _link_name(conn, client_id, "payment_method", row["payment_method_id"])
                    if row["payment_method_id"]
                    else None
                )
                if not pay_method:
                    missing.append(
                        f"Link needed: payment method for transaction {row['id']}"
                    )
                    pay_method = ""
                splits = [
                    {"account": exp_name, "name": vendor_name, "amount_cents": subtotal, "memo": memo}
                ]
                if hst_amt:
                    item_name = (
                        _link_name(conn, client_id, "tax_item", row["hst_gst_tax_id"], "purchase")
                        if row["hst_gst_tax_id"]
                        else None
                    )
                    if not item_name:
                        missing.append(
                            f"Link needed: QB purchase tax item for HST/GST tax #{row['hst_gst_tax_id']}"
                        )
                    elif not hst_account:
                        missing.append("Link needed: HST/GST account")
                    elif not tax_vendor:
                        missing.append("Link needed: tax vendor")
                    else:
                        price = (
                            f"{taxes_service.format_rate(row['hst_rate'])}%"
                            if row["hst_rate"] is not None
                            else ""
                        )
                        splits.append(
                            {
                                "account": hst_account,
                                "name": tax_vendor,
                                "amount_cents": hst_amt,
                                "memo": memo,
                                "invitem": item_name,
                                "price": price,
                            }
                        )
                bill_docnum = docnum or f"IBK-{row['id']}"
                blocks.append(TxnBlock("BILL", row["txn_date"], ap_account, vendor_name, -total, splits, bill_docnum, memo))
                pay_splits = [
                    {
                        "account": ap_account,
                        "name": vendor_name,
                        "amount_cents": total,
                        "memo": memo,
                        "paymeth": pay_method,
                        "linktype": "BILL",
                        "linkrefnum": bill_docnum,
                    }
                ]
                blocks.append(TxnBlock("BILLPMT", row["txn_date"], statement_account, vendor_name, -total, pay_splits, docnum, memo))
            else:
                # Refund: plain splits, tax reversed on the HST/GST account.
                splits = [
                    {"account": exp_name, "name": vendor_name, "amount_cents": -subtotal, "memo": memo}
                ]
                if hst_amt:
                    if not hst_account:
                        missing.append("Link needed: HST/GST account")
                    else:
                        splits.append(
                            {
                                "account": hst_account,
                                "name": vendor_name,
                                "amount_cents": -hst_amt,
                                "memo": memo,
                            }
                        )
                trns_type = "DEPOSIT" if account_type == "Bank" else "CCARD REFUND"
                blocks.append(TxnBlock(trns_type, row["txn_date"], statement_account, vendor_name, total, splits, docnum, memo))
        elif ttype == "receivable":
            customer_name = require_name(
                "customer", row["customer_id"], "", f"customer for transaction {row['id']}"
            )
            method_name = require_name(
                "payment_method", row["payment_method_id"], "", f"payment method for transaction {row['id']}"
            )
            undeposited = _special_name(conn, client_id, "undeposited_funds") or ""
            if not undeposited:
                missing.append("Link needed: Undeposited Funds account")
            ar_name = _special_name(conn, client_id, "accounts_receivable") or ""
            if not ar_name:
                missing.append("Link needed: Accounts Receivable account")
            splits = [
                {
                    "account": ar_name,
                    "name": customer_name,
                    "amount_cents": -total,
                    "memo": memo,
                    "paymeth": method_name,
                }
            ]
            blocks.append(TxnBlock("PAYMENT", row["txn_date"], undeposited, customer_name, total, splits, docnum, memo))
        elif ttype == "payment":
            from_name = require_name(
                "account", row["from_account_id"], "", f"from account for transaction {row['id']}"
            )
            splits = [
                {"account": statement_account, "name": "", "amount_cents": total, "memo": memo}
            ]
            blocks.append(TxnBlock("TRANSFER", row["txn_date"], from_name, "", -total, splits, docnum, memo))

    # Dedupe missing while preserving order
    seen = set()
    unique_missing = []
    for item in missing:
        if item not in seen:
            seen.add(item)
            unique_missing.append(item)
    return blocks, unique_missing, warnings, [r["id"] for r in rows]


def create_qb_export(conn, upload_dir: Path, client_id: int, statement_id: int):
    statement = get_statement(conn, client_id, statement_id)
    blocks, missing, warnings, txn_ids = generate_blocks(conn, client_id, statement_id)
    if missing:
        raise ValidationError("Missing QuickBooks links: " + "; ".join(missing))
    if not blocks:
        raise ValidationError("This statement has no transactions to export.")
    date_format = get_date_format(conn, client_id)
    data = render_iif(blocks, date_format)
    already = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE statement_id = ? AND qb_exported_at IS NOT NULL",
        (statement_id,),
    ).fetchone()[0]
    if already:
        warnings.append(f"{already} transaction(s) on this statement were already exported; importing again into QuickBooks will duplicate them.")
    export_dir = upload_dir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    stored_path = f"{client_id}/{uuid.uuid4().hex}.iif"
    final = export_dir / stored_path
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(data)
    stem = Path(statement.original_filename).stem or "statement"
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in stem).strip("-") or "statement"
    try:
        with conn:
            cursor = conn.execute(
                "INSERT INTO qb_exports (client_id, statement_id, filename, stored_path, row_count) VALUES (?, ?, ?, ?, ?)",
                (client_id, statement_id, f"{safe}-qb.iif", stored_path, len(blocks)),
            )
            export_id = cursor.lastrowid
            filename = f"{safe}-qb-{export_id}.iif"
            conn.execute("UPDATE qb_exports SET filename = ? WHERE id = ?", (filename, export_id))
            conn.executemany(
                "UPDATE transactions SET qb_exported_at = datetime('now'), qb_batch_id = ? WHERE id = ?",
                [(export_id, tid) for tid in txn_ids],
            )
    except BaseException:
        final.unlink(missing_ok=True)
        raise
    record = conn.execute("SELECT * FROM qb_exports WHERE id = ?", (export_id,)).fetchone()
    return record, warnings


def list_qb_exports(conn, client_id, statement_id=None):
    get_client(conn, client_id)
    if statement_id is not None:
        return conn.execute(
            "SELECT * FROM qb_exports WHERE client_id = ? AND statement_id = ? ORDER BY id DESC",
            (client_id, statement_id),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM qb_exports WHERE client_id = ? ORDER BY id DESC", (client_id,)
    ).fetchall()


def get_qb_export(conn, client_id, export_id):
    row = conn.execute(
        "SELECT * FROM qb_exports WHERE id = ? AND client_id = ?", (export_id, client_id)
    ).fetchone()
    if row is None:
        raise NotFoundError("QuickBooks export not found.")
    return row


def qb_export_path(upload_dir: Path, record) -> Path:
    base = (upload_dir / "exports").resolve()
    path = (base / record["stored_path"]).resolve()
    if base not in path.parents:
        raise NotFoundError("Export file not found.")
    return path
