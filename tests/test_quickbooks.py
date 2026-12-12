import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config
from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import customers as customers_service
from ibk.services import taxes as taxes_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import ValidationError
from ibk.services.quickbooks.iif import parse_iif, parse_money
from ibk.services.quickbooks import quickbooks as qb

FIXTURE = Path(__file__).parent / "fixtures" / "qb_lists.iif"


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def client_id(conn):
    return clients_service.create_client(conn, "Acme Ltd")


def test_parser_reads_lists_fixture():
    doc = parse_iif(FIXTURE.read_bytes())
    assert len(doc.sections["ACCNT"]) == 7
    assert len(doc.sections["CUST"]) == 2
    assert doc.sections["CUST"][1]["NAME"] == "Parent,Jobs:Kid Job"
    assert parse_money(doc.sections["ACCNT"][0]["OBAMOUNT"]) is not None
    tax_items = [r for r in doc.sections["INVITEM"] if r["INVITEMTYPE"] == "COMPTAX"]
    assert len(tax_items) == 2


def test_parser_decodes_cp1252():
    data = "!VEND\tNAME\nVEND\tMinist".encode("cp1252") + b"\xe8re\n"
    doc = parse_iif(data)
    assert doc.sections["VEND"][0]["NAME"] == "Ministère"


def _add_statement(conn, client_id, account_id, txns, account_type="Bank"):
    cursor = conn.execute(
        "INSERT INTO statements (client_id, account_id, original_filename, stored_path, "
        "content_type, size_bytes, sha256, status) VALUES (?, ?, 'sep.pdf', 'sep.pdf', "
        "'application/pdf', 10, ?, 'extracted')",
        (client_id, account_id, uuid.uuid4().hex),
    )
    statement_id = cursor.lastrowid
    period_id = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
        "VALUES (?, 1, '2025-09-01', '2025-09-30', 'vision')",
        (statement_id,),
    ).lastrowid
    for txn in txns:
        conn.execute(
            "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
            "amount_cents, txn_type, vendor_id, expense_account_id, customer_id, "
            "payment_method_id, deposit_type_id, hst_gst_tax_id, pst_tax_id, cheque_no) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                period_id, statement_id, txn.get("date", "2025-09-05"), txn["description"],
                txn.get("direction", "debit"), txn.get("amount", 11300),
                txn.get("txn_type", "expense"), txn.get("vendor_id"), txn.get("expense_id"),
                txn.get("customer_id"), txn.get("payment_method_id"),
                txn.get("deposit_type_id"), txn.get("hst_tax_id"), txn.get("pst_tax_id"),
                txn.get("cheque_no", ""),
            ),
        )
    conn.commit()
    return statement_id


def _setup_links(conn, client_id, account_id, vendor_id, expense_id, customer_id, method_id, hst_tax_id=None):
    qb.upsert_link(conn, client_id, "account", account_id, "Chequing", "8", "BANK", "1000")
    qb.upsert_link(conn, client_id, "vendor", vendor_id, "Amazon", "61")
    qb.upsert_link(conn, client_id, "expense_account", expense_id, "Office Supplies New", "36", "EXP", "6790")
    qb.upsert_link(conn, client_id, "customer", customer_id, "Acme Customer", "5")
    qb.upsert_link(conn, client_id, "payment_method", method_id, "Cheque", "2")
    qb.upsert_link(conn, client_id, "special", None, "GST/HST Payable", role="gst_hst_payable")
    qb.upsert_link(conn, client_id, "special", None, "Undeposited Funds", role="undeposited_funds")
    qb.upsert_link(conn, client_id, "special", None, "Accounts Receivable", role="accounts_receivable")
    qb.upsert_link(conn, client_id, "special", None, "Accounts Payable", role="accounts_payable")
    qb.upsert_link(conn, client_id, "special", None, "Receiver General", role="tax_vendor")
    if hst_tax_id is not None:
        qb.upsert_link(conn, client_id, "tax_item", hst_tax_id, "GST On Purchase 5%", "101", "COMPTAX", "5.0%", "purchase")


def test_apply_import_creates_and_links(conn, client_id, tmp_path):
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon")
    batch_id = qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())
    selections = {
        "acc_0": "skip",  # Chequing bank account: skip in this test
        "acc_6": "create_expense",
        "cust_0": "create",
        "cust_1": "skip",
        "vend_0": f"vendor:{vendor}",
        "vend_1": "create",
        "paymeth_0": "create",
        "paymeth_1": "skip",
    }
    hst_id = taxes_service.create_tax(conn, client_id, "hst_gst", "GST 5%", "5")
    selections["taxitem_0"] = f"tax:{hst_id}"
    specials = {
        "accounts_receivable": "Accounts Receivable",
        "undeposited_funds": "Undeposited Funds",
        "gst_hst_payable": "GST/HST Payable",
        "tax_vendor": "Receiver General",
    }

    batch = qb.apply_import(conn, tmp_path, client_id, batch_id, selections, specials)

    assert batch["status"] == "applied"
    assert batch["created_count"] >= 3  # expense, customer, vendor
    names = {e.name for e in clients_service.list_expense_accounts(conn, client_id)}
    assert "Office Supplies New" in names
    aliases = {a.alias for a in vendors_service.list_aliases(conn, client_id, vendor)}
    assert "AMAZON.COM" in aliases
    assert qb.find_special(conn, client_id, "undeposited_funds")["qb_name"] == "Undeposited Funds"
    assert qb.find_special(conn, client_id, "gst_hst_payable")["qb_name"] == "GST/HST Payable"
    assert qb.find_link(conn, client_id, "tax_item", hst_id, "purchase")["qb_name"] == "GST On Purchase 5%"
    assert qb.find_link(conn, client_id, "tax_code", None, "code_G") is not None
    assert qb.find_special(conn, client_id, "tax_vendor")["qb_name"] == "Receiver General"
    with pytest.raises(ValidationError, match="already been applied"):
        qb.apply_import(conn, tmp_path, client_id, batch_id, selections, specials)


def test_export_generation_blocks_and_balance(conn, client_id, tmp_path):
    account_id = clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "7888")
    office = next(
        e.id for e in clients_service.list_expense_accounts(conn, client_id) if e.name == "Office expenses"
    )
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    from ibk.services import transaction_lists as lists_service

    method = next(m.id for m in lists_service.list_items(conn, client_id, "payment_method") if m.name == "Cheque")
    hst_id = taxes_service.create_tax(conn, client_id, "hst_gst", "GST 5%", "5")
    statement_id = _add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP", "amount": 10500, "vendor_id": vendor, "expense_id": office, "hst_tax_id": hst_id, "cheque_no": "1042"},
        {"description": "ACME PAYMENT", "direction": "credit", "amount": 50000, "txn_type": "receivable", "customer_id": customer, "payment_method_id": method, "hst_tax_id": hst_id},
    ])

    with pytest.raises(ValidationError, match="Missing QuickBooks links"):
        qb.create_qb_export(conn, tmp_path, client_id, statement_id)

    conn.execute("UPDATE accounts SET qb_payment_method = 'Cheque' WHERE id = ?", (account_id,))
    conn.commit()
    _setup_links(conn, client_id, account_id, vendor, office, customer, method, hst_id)
    record, warnings = qb.create_qb_export(conn, tmp_path, client_id, statement_id)

    data = qb.qb_export_path(tmp_path, record).read_bytes()
    assert b"TAXCODE" not in data
    doc = parse_iif(data)
    assert len(doc.transactions) == 3
    by_type = {b["trns"]["TRNSTYPE"]: b for b in doc.transactions}
    assert set(by_type) == {"BILL", "BILLPMT", "PAYMENT"}
    bill = by_type["BILL"]
    assert bill["trns"]["ACCNT"] == "Accounts Payable" and bill["trns"]["AMOUNT"] == "-105.00"
    assert bill["trns"]["DOCNUM"] == "1042"
    split_amounts = [float(s["AMOUNT"]) for s in bill["splits"]]
    assert abs(sum(split_amounts) + float(bill["trns"]["AMOUNT"])) < 0.001
    by_account = {s["ACCNT"]: float(s["AMOUNT"]) for s in bill["splits"]}
    assert by_account == {"Office Supplies New": 100.00, "GST/HST Payable": 5.00}
    tax_split = next(s for s in bill["splits"] if s.get("INVITEM"))
    assert tax_split["INVITEM"] == "GST On Purchase 5%"
    assert tax_split["NAME"] == "Receiver General"
    billpmt = by_type["BILLPMT"]
    assert billpmt["trns"]["ACCNT"] == "Chequing" and billpmt["trns"]["AMOUNT"] == "-105.00"
    pay_split = billpmt["splits"][0]
    assert pay_split["ACCNT"] == "Accounts Payable"
    assert pay_split["PAYMETH"] == "Cheque"
    assert pay_split["LINKTYPE"] == "BILL" and pay_split["LINKREFNUM"] == "1042"
    payment = by_type["PAYMENT"]
    assert payment["trns"]["ACCNT"] == "Undeposited Funds"
    # Receivables post gross to A/R; the HST/GST on the row stays CSV-only.
    assert len(payment["splits"]) == 1 and float(payment["splits"][0]["AMOUNT"]) == -500.00
    assert payment["splits"][0]["PAYMETH"] == "Cheque"
    marked = conn.execute(
        "SELECT COUNT(*) FROM transactions WHERE statement_id = ? AND qb_batch_id = ?",
        (statement_id, record["id"]),
    ).fetchone()[0]
    assert marked == 2


@pytest.fixture
def http(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd"})
        yield test_client


def test_quickbooks_page_and_import_flow(http, tmp_path):
    page = http.get("/clients/1/quickbooks")
    assert page.status_code == 200
    assert "QuickBooks links" in page.text
    # Bar is present with Apply Import disabled while no preview is open.
    assert 'class="sticky-actions qb-actions"' in page.text
    assert "disabled>Apply Import</button>" in page.text

    uploaded = http.post(
        "/clients/1/quickbooks/import",
        files={"file": ("qb.iif", FIXTURE.read_bytes(), "text/plain")},
        follow_redirects=False,
    )
    assert uploaded.status_code == 303
    preview = http.get("/clients/1/quickbooks?preview=1")
    assert "Office Supplies New" in preview.text
    assert "GST On Purchase 5%" in preview.text
    assert ">Create IBK account</option>" in preview.text
    assert 'name="acc_last4_0"' in preview.text
    # Pinned bar: export form on the left, Apply Import (preview form) on the right.
    assert 'class="sticky-actions qb-actions"' in preview.text
    assert 'id="qb-export-form"' in preview.text
    assert 'id="qb-export-statement" required' in preview.text
    assert 'form="qb-preview-form"' in preview.text
    assert ">Apply Import</button>" in preview.text
    assert "disabled>Apply Import" not in preview.text
    # The mid-page export selector was replaced by the bar.
    assert preview.text.count('id="qb-export-statement"') == 1

    applied = http.post(
        "/clients/1/quickbooks/imports/1/apply",
        data={"acc_6": "create_expense", "cust_0": "create", "vend_1": "create", "paymeth_0": "create"},
        follow_redirects=False,
    )
    assert applied.status_code == 303
    assert "Office Supplies New" in http.get("/clients/1/quickbooks").text


def test_apply_import_allows_sharing_a_qb_name(conn, client_id, tmp_path):
    first = vendors_service.create_vendor(conn, client_id, "First Vendor")
    second = vendors_service.create_vendor(conn, client_id, "Second Vendor")
    data = (
        "!VEND\tNAME\tREFNUM\tPRINTAS\tHIDDEN\tDELCOUNT\n"
        "VEND\tSame Name\t1\tSame Name\tN\t0\n"
        "VEND\tSame Name\t2\tSame Name\tN\t0\n"
    ).encode("cp1252")
    batch_id = qb.store_import(conn, tmp_path, client_id, "dup.iif", data)

    batch = qb.apply_import(
        conn, tmp_path, client_id, batch_id,
        {"vend_0": f"vendor:{first}", "vend_1": f"vendor:{second}"},
        {},
    )
    assert batch["status"] == "applied"
    assert qb.find_link(conn, client_id, "vendor", first)["qb_name"] == "Same Name"
    assert qb.find_link(conn, client_id, "vendor", second)["qb_name"] == "Same Name"


def test_apply_import_creates_bank_account(conn, client_id, tmp_path):
    batch_id = qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())

    with pytest.raises(ValidationError, match="last 4 digits"):
        qb.apply_import(conn, tmp_path, client_id, batch_id, {"acc_0": "create_account"}, {})
    assert qb.get_import(conn, client_id, batch_id)["status"] == "pending"

    batch = qb.apply_import(
        conn, tmp_path, client_id, batch_id,
        {"acc_0": "create_account", "acc_last4_0": "7888"},
        {},
    )

    assert batch["status"] == "applied"
    accounts = clients_service.list_accounts(conn, client_id)
    created = [a for a in accounts if a.name == "Chequing"]
    assert len(created) == 1
    assert created[0].account_type == "Bank" and created[0].last4 == "7888"
    link = qb.find_link(conn, client_id, "account", created[0].id)
    assert link["qb_name"] == "Chequing" and link["qb_type"] == "BANK"


def test_apply_import_creates_credit_account_for_ccard(conn, client_id, tmp_path):
    data = (
        "!ACCNT\tNAME\tREFNUM\tACCNTTYPE\tACCNUM\tBANKNUM\tHIDDEN\tDELCOUNT\n"
        "ACCNT\tVisa Card\t13\tCCARD\t2052\t9012\tN\t0\n"
    ).encode("cp1252")
    batch_id = qb.store_import(conn, tmp_path, client_id, "card.iif", data)

    qb.apply_import(
        conn, tmp_path, client_id, batch_id,
        {"acc_0": "create_account", "acc_last4_0": "9012"},
        {},
    )

    account = clients_service.list_accounts(conn, client_id)[0]
    assert account.name == "Visa Card"
    assert account.account_type == "Credit" and account.last4 == "9012"


def test_expense_account_link_set_change_and_clear(conn, client_id, tmp_path):
    qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())
    first = clients_service.create_expense_account(conn, client_id, "Supplies")
    second = clients_service.create_expense_account(conn, client_id, "Office")

    assert [a["name"] for a in qb.imported_entities(conn, tmp_path, client_id, "expense_account")] == [
        "Office Supplies New"
    ]

    qb.set_entity_link(conn, tmp_path, client_id, "expense_account", first, "Office Supplies New")
    assert qb.entity_links(conn, client_id, "expense_account") == {first: "Office Supplies New"}
    link = qb.find_link(conn, client_id, "expense_account", first)
    assert (link["qb_refnum"], link["qb_type"], link["qb_number"]) == ("36", "EXP", "6790")

    qb.set_entity_link(conn, tmp_path, client_id, "expense_account", second, "office supplies new")
    assert qb.entity_links(conn, client_id, "expense_account") == {
        first: "Office Supplies New",
        second: "Office Supplies New",
    }

    qb.set_entity_link(conn, tmp_path, client_id, "expense_account", first, "")
    assert qb.entity_links(conn, client_id, "expense_account") == {second: "Office Supplies New"}

    qb.set_entity_link(conn, tmp_path, client_id, "expense_account", second, "")
    assert qb.entity_links(conn, client_id, "expense_account") == {}


def test_expense_account_link_rejects_names_not_in_imports(conn, client_id, tmp_path):
    expense = clients_service.create_expense_account(conn, client_id, "Supplies")
    qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())

    with pytest.raises(ValidationError, match="imported lists"):
        qb.set_entity_link(conn, tmp_path, client_id, "expense_account", expense, "Made Up Account")
    assert qb.entity_links(conn, client_id, "expense_account") == {}


def test_expense_account_link_ignores_non_expense_accounts(conn, client_id, tmp_path):
    expense = clients_service.create_expense_account(conn, client_id, "Supplies")
    qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())

    with pytest.raises(ValidationError, match="imported lists"):
        qb.set_entity_link(conn, tmp_path, client_id, "expense_account", expense, "Chequing")


def test_account_vendor_and_customer_links_use_their_own_imported_lists(conn, client_id, tmp_path):
    qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())
    account = clients_service.create_account(conn, client_id, "TD Chequing", "Bank", "CAD", "1234")
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon")
    customer = customers_service.create_customer(conn, client_id, "Acme")

    assert [a["name"] for a in qb.imported_entities(conn, tmp_path, client_id, "account")] == ["Chequing"]
    assert "Amazon" in {v["name"] for v in qb.imported_entities(conn, tmp_path, client_id, "vendor")}
    assert "Acme Customer" in {c["name"] for c in qb.imported_entities(conn, tmp_path, client_id, "customer")}

    qb.set_entity_link(conn, tmp_path, client_id, "account", account, "Chequing")
    qb.set_entity_link(conn, tmp_path, client_id, "vendor", vendor, "Amazon")
    qb.set_entity_link(conn, tmp_path, client_id, "customer", customer, "Acme Customer")
    assert qb.entity_links(conn, client_id, "account") == {account: "Chequing"}
    assert qb.entity_links(conn, client_id, "vendor") == {vendor: "Amazon"}
    assert qb.entity_links(conn, client_id, "customer") == {customer: "Acme Customer"}

    with pytest.raises(ValidationError, match="imported lists"):
        qb.set_entity_link(conn, tmp_path, client_id, "account", account, "Sales")
    with pytest.raises(ValidationError, match="imported lists"):
        qb.set_entity_link(conn, tmp_path, client_id, "customer", customer, "Chequing")


def test_unlinked_entities_lists_records_the_statement_uses(conn, client_id, tmp_path):
    qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())
    office = clients_service.create_expense_account(conn, client_id, "Supplies")
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    statement_id = _add_statement(
        conn, client_id, clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "7888"),
        [
            {"description": "AMAZON", "vendor_id": vendor, "expense_id": office},
            {"description": "PAYMENT", "txn_type": "receivable", "customer_id": customer},
        ],
    )
    names = {(m["label"], m["name"]) for m in qb.unlinked_entities(conn, client_id, statement_id)}
    assert names == {
        ("Account", "Chequing"),
        ("Vendor", "Amazon"),
        ("Expense account", "Supplies"),
        ("Customer", "Acme Customer"),
    }

    qb.set_entity_link(conn, tmp_path, client_id, "vendor", vendor, "Amazon")
    qb.set_entity_link(conn, tmp_path, client_id, "customer", customer, "Acme Customer")
    names = {m["name"] for m in qb.unlinked_entities(conn, client_id, statement_id)}
    assert names == {"Chequing", "Supplies"}


def test_missing_qb_links_groups_by_record_and_counts_unassigned(conn, client_id, tmp_path):
    from ibk.services import transaction_lists as lists_service

    account = clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "7888")
    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    method = next(m.id for m in lists_service.list_items(conn, client_id, "payment_method") if m.name == "Cheque")
    hst_id = taxes_service.create_tax(conn, client_id, "hst_gst", "GST 5%", "5")
    office = clients_service.create_expense_account(conn, client_id, "Supplies")
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    statement_id = _add_statement(conn, client_id, account, [
        {"description": "UNMATCHED SHOP"},
        {"description": "ACME PAYMENT", "direction": "credit", "amount": 50000,
         "txn_type": "receivable", "customer_id": customer, "payment_method_id": method},
        {"description": "AMZN MKTP", "amount": 10500, "vendor_id": vendor,
         "expense_id": office, "hst_tax_id": hst_id},
    ])

    result = qb.missing_qb_links(conn, client_id, statement_id)

    assert "Account: Chequing" in result["missing"]
    assert "Customer: Acme Customer" in result["missing"]
    assert "Payment method: Cheque" in result["missing"]
    assert "Undeposited Funds account" in result["missing"]
    assert "Accounts Receivable account" in result["missing"]
    assert "HST/GST account" in result["missing"]
    assert "Tax vendor" in result["missing"]
    assert "HST/GST purchase tax item: GST 5%" in result["missing"]
    assert "Accounts Payable account" in result["missing"]
    assert "Payment method for account: Chequing" in result["missing"]
    assert "1 transaction with no expense account matched" in result["unassigned"]
    assert "1 transaction with no vendor matched" in result["unassigned"]


def test_excluded_transactions_are_not_exported_to_quickbooks(conn, client_id, tmp_path):
    account = clients_service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "7888")
    office = clients_service.create_expense_account(conn, client_id, "Supplies")
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    from ibk.services import transaction_lists as lists_service

    method = next(m.id for m in lists_service.list_items(conn, client_id, "payment_method") if m.name == "Cheque")
    statement_id = _add_statement(conn, client_id, account, [
        {"description": "AMZN MKTP", "amount": 1000, "vendor_id": vendor, "expense_id": office},
    ])
    conn.execute("UPDATE transactions SET excluded = 1 WHERE statement_id = ?", (statement_id,))
    conn.commit()
    _setup_links(conn, client_id, account, vendor, office, customer, method)

    with pytest.raises(ValidationError, match="no transactions to export"):
        qb.create_qb_export(conn, tmp_path, client_id, statement_id)
    assert qb.missing_qb_links(conn, client_id, statement_id) == {
        "missing": [], "unassigned": [], "payment_method_missing": False,
    }


def test_apply_import_create_qb_tax_and_rate_match_rule(conn, client_id, tmp_path):
    batch_id = qb.store_import(conn, tmp_path, client_id, "qb.iif", FIXTURE.read_bytes())
    wrong_rate = taxes_service.create_tax(conn, client_id, "hst_gst", "HST 13%", "13")

    with pytest.raises(ValidationError, match="same rate"):
        qb.apply_import(conn, tmp_path, client_id, batch_id, {"taxitem_0": f"tax:{wrong_rate}"}, {})
    assert qb.get_import(conn, client_id, batch_id)["status"] == "pending"

    batch = qb.apply_import(conn, tmp_path, client_id, batch_id, {"taxitem_0": "create_qb"}, {})
    assert batch["status"] == "applied"
    created = next(
        t for t in taxes_service.list_taxes(conn, client_id)
        if t.name == "GST On Purchase 5% (QB)"
    )
    assert created.rate_e4 == 50000
    assert qb.find_link(conn, client_id, "tax_item", created.id, "purchase")["qb_name"] == "GST On Purchase 5%"


def test_date_format_inferred_from_transaction_dates(conn, client_id, tmp_path):
    data = (
        "!TRNS\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\n"
        "TRNS\tCHECK\t24/08/2026\tChequing\tVendor\t-10.00\n"
    ).encode("cp1252")
    with pytest.raises(ValidationError, match="Detected QuickBooks date format DD/MM/YYYY"):
        qb.store_import(conn, tmp_path, client_id, "txn.iif", data)
    assert qb.get_date_format(conn, client_id) == "DD/MM/YYYY"

    data = (
        "!TRNS\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\n"
        "TRNS\tCHECK\t08/24/2026\tChequing\tVendor\t-10.00\n"
    ).encode("cp1252")
    with pytest.raises(ValidationError, match="Detected QuickBooks date format MM/DD/YYYY"):
        qb.store_import(conn, tmp_path, client_id, "txn2.iif", data)
    assert qb.get_date_format(conn, client_id) == "MM/DD/YYYY"


def test_default_date_format_is_iso(conn, client_id):
    assert qb.get_date_format(conn, client_id) == "YYYY-MM-DD"
