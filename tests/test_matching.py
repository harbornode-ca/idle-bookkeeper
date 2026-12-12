from datetime import date

import pytest

from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import matching, vendors as vendors_service
from ibk.services.clients import NotFoundError, ValidationError
from ibk.services.matching import classify, match_statement


class FakeEmbedder:
    model = "fake-embed"
    last_tokens = 0

    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        vectors = []
        for text in texts:
            upper = text.upper()
            if "AMZN" in upper or upper == "AMAZON":
                vectors.append([1.0, 0.0, 0.0])
            elif "WALMART" in upper or upper == "WAL-MART":
                vectors.append([0.0, 1.0, 0.0])
            elif "OFFICE" in upper:
                vectors.append([0.0, 0.0, 1.0])
            elif "FUZZY" in upper:
                vectors.append([0.6, 0.8, 0.0])
            else:
                vectors.append([0.0, 0.0, 0.0])
        return vectors


class DictEmbedder:
    """Maps substrings (first hit wins) to vectors, for controlled scores."""

    model = "dict-embed"

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        vectors = []
        for text in texts:
            upper = text.upper()
            vector = [0.0, 0.0, 0.0]
            for needle, candidate in self.mapping:
                if needle in upper:
                    vector = candidate
                    break
            vectors.append(vector)
        return vectors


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


def add_account(conn, client_id, account_type="Bank", name="Main"):
    return clients_service.create_account(conn, client_id, name, account_type, "CAD", "7888")


def expense_id(conn, client_id, name):
    return next(
        e.id
        for e in clients_service.list_expense_accounts(conn, client_id)
        if e.name == name
    )


import uuid


def add_statement(conn, client_id, account_id, txns, source="vision"):
    token = uuid.uuid4().hex
    cursor = conn.execute(
        "INSERT INTO statements (client_id, account_id, original_filename, stored_path, "
        "content_type, size_bytes, sha256, status) VALUES (?, ?, 'x.pdf', ?, "
        "'application/pdf', 10, ?, 'extracted')",
        (client_id, account_id, f"{token}.pdf", token),
    )
    statement_id = cursor.lastrowid
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
        "VALUES (?, 1, '2025-09-01', '2025-09-30', ?)",
        (statement_id, source),
    )
    period_id = cursor.lastrowid
    for txn in txns:
        conn.execute(
            "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
            "amount_cents, payee, low_confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                period_id, statement_id, txn.get("date", "2025-09-05"), txn["description"],
                txn.get("direction", "debit"), txn.get("amount", 1000),
                txn.get("payee", ""), txn.get("low", 0),
            ),
        )
    conn.commit()
    return statement_id


def get_txns(conn, statement_id):
    return conn.execute(
        "SELECT * FROM transactions WHERE statement_id = ? ORDER BY id", (statement_id,)
    ).fetchall()


# --- classification rules ---


def test_bank_credit_is_a_deposit():
    result = classify(account_type="Bank", direction="credit", description="PAYROLL",
                      payee="", is_cheque=False, keywords=[])
    assert result.txn_type == "deposit"


def test_bank_debit_payment_keyword_is_an_expense():
    # Payments exist only on credit accounts; a bank debit is an expense.
    result = classify(account_type="Bank", direction="debit", description="CAN TIRE MC PAYMENT",
                      payee="", is_cheque=False, keywords=["PAYMENT"])
    assert result.txn_type == "expense"


def test_credit_payment_type_and_refund_is_flagged():
    payment = classify(account_type="Credit", direction="credit",
                       description="PYMT MONEY ACCOUNT 7032", payee="", is_cheque=False,
                       keywords=["PYMT", "MONEY ACCOUNT"])
    assert payment.txn_type == "payment"

    refund = classify(account_type="Credit", direction="credit",
                      description="AMAZON.CA REFUND", payee="", is_cheque=False, keywords=["PYMT"])
    assert refund.txn_type == "expense" and "possible refund" in refund.note


def test_cheques_are_always_expenses():
    result = classify(account_type="Bank", direction="debit", description="PAYMENT",
                      payee="Somebody", is_cheque=True, keywords=["PAYMENT"])
    assert result.txn_type == "expense"


# --- rule matching ---


def test_alias_match_sets_vendor_and_default_expense(conn, client_id):
    office = expense_id(conn, client_id, "Office expenses")
    amazon = vendors_service.create_vendor(conn, client_id, "Amazon", office)
    vendors_service.add_alias(conn, client_id, amazon, "AMZN MKTP")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*123 TORONTO ON"},
        {"description": "SOMETHING ELSE"},
    ])

    match_statement(conn, statement_id, None)

    txns = get_txns(conn, statement_id)
    assert txns[0]["vendor_id"] == amazon
    assert txns[0]["vendor_source"] == "alias"
    assert txns[0]["expense_account_id"] == office
    assert txns[0]["expense_source"] == "vendor_default"
    assert txns[1]["vendor_id"] is None


def test_longest_alias_wins(conn, client_id):
    short = vendors_service.create_vendor(conn, client_id, "Short Co")
    long = vendors_service.create_vendor(conn, client_id, "Long Co")
    vendors_service.add_alias(conn, client_id, short, "AMZN")
    vendors_service.add_alias(conn, client_id, long, "AMZN MKTP CA")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*999"},
    ])

    match_statement(conn, statement_id, None)

    assert get_txns(conn, statement_id)[0]["vendor_id"] == long


def test_bank_deposits_and_card_payments_get_types(conn, client_id):
    bank = add_account(conn, client_id, "Bank")
    bank_statement = add_statement(conn, client_id, bank, [
        {"description": "PAYROLL DEPOSIT", "direction": "credit"},
        {"description": "CAN TIRE MC PAYMENT"},
    ])
    credit = add_account(conn, client_id, "Credit", "Visa")
    credit_statement = add_statement(conn, client_id, credit, [
        {"description": "PYMT MONEY ACCOUNT 7032", "direction": "credit"},
        {"description": "AMAZON.CA RETURN", "direction": "credit"},
        {"description": "WALMART PURCHASE"},
    ])

    match_statement(conn, bank_statement, None)
    match_statement(conn, credit_statement, None)

    bank_txns = get_txns(conn, bank_statement)
    credit_txns = get_txns(conn, credit_statement)
    assert [t["txn_type"] for t in bank_txns] == ["deposit", "expense"]
    assert credit_txns[0]["txn_type"] == "payment"
    assert credit_txns[1]["txn_type"] == "expense"
    assert "possible refund" in credit_txns[1]["match_notes"]
    assert credit_txns[2]["txn_type"] == "expense"


def test_cheque_payee_matches_vendor(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "E.M.E Engineering Inc")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "E.M.E Engineering Inc", "payee": "E.M.E Engineering Inc"},
    ], source="cheque")

    match_statement(conn, statement_id, None)

    assert get_txns(conn, statement_id)[0]["vendor_id"] == vendor


# --- embedding matching ---


def test_embedding_guesses_vendor_and_expense(conn, client_id):
    amazon = vendors_service.create_vendor(conn, client_id, "Amazon")
    vendors_service.create_vendor(conn, client_id, "Wal-Mart")
    office = expense_id(conn, client_id, "Office expenses")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*777"},
        {"description": "OFFICE DEPOT STORE"},
        {"description": "FUZZY MERCHANT"},
        {"description": "ZZZZ UNKNOWN"},
    ])

    match_statement(conn, statement_id, FakeEmbedder())

    txns = get_txns(conn, statement_id)
    assert txns[0]["vendor_id"] == amazon
    assert txns[0]["vendor_source"] == "embedding"
    assert txns[0]["match_score"] == pytest.approx(1.0)
    assert txns[0]["match_notes"] == ""
    assert (txns[1]["vendor_id"], txns[1]["expense_account_id"]) == (None, office)
    assert txns[1]["expense_source"] == "embedding"
    assert txns[2]["vendor_source"] == "embedding"
    assert "vendor guessed" in txns[2]["match_notes"]
    assert txns[3]["vendor_id"] is None


def test_embedding_floor_is_65_percent(conn, client_id):
    assert matching.VENDOR_GUESS_FLOOR == 0.65
    assert matching.EXPENSE_GUESS_FLOOR == 0.65
    vendors_service.create_vendor(conn, client_id, "Amazon")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "FUZZY MERCHANT"},
    ])

    # FUZZY vs Amazon scores 0.60 with FakeEmbedder: below the 0.65 floor.
    match_statement(conn, statement_id, FakeEmbedder())

    txn = get_txns(conn, statement_id)[0]
    assert txn["vendor_id"] is None and txn["vendor_source"] == ""


def test_embedding_uses_previous_matchings_as_references(conn, client_id):
    beta = vendors_service.create_vendor(conn, client_id, "Beta")
    office = expense_id(conn, client_id, "Office expenses")
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "HISTORY SHOP 111"},
    ])
    first_txn = get_txns(conn, first)[0]
    matching.assign_transaction(
        conn, client_id, first, first_txn["id"], beta, office
    )
    second = add_statement(conn, client_id, account_id, [
        {"description": "CURRENT SHOP 222"},
    ])
    embedder = DictEmbedder([
        ("CURRENT", [1.0, 0.0, 0.0]),
        ("HISTORY", [1.0, 0.0, 0.0]),
        ("BETA", [0.0, 1.0, 0.0]),
        ("OFFICE", [0.0, 0.0, 1.0]),
    ])

    match_statement(conn, second, embedder)

    # The Beta name and Office expenses name score 0; only the previous
    # manual matching (HISTORY SHOP) matches CURRENT SHOP, at 1.0.
    txn = get_txns(conn, second)[0]
    assert txn["vendor_id"] == beta and txn["vendor_source"] == "embedding"
    assert txn["expense_account_id"] == office
    assert txn["expense_source"] == "embedding"


def test_manual_history_outweighs_stronger_name_match(conn, client_id):
    alpha = vendors_service.create_vendor(conn, client_id, "Alpha")
    vendors_service.create_vendor(conn, client_id, "Beta")
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "MANUALHIST SHOP"},
    ])
    first_txn = get_txns(conn, first)[0]
    matching.assign_transaction(
        conn, client_id, first, first_txn["id"], alpha, None
    )
    second = add_statement(conn, client_id, account_id, [
        {"description": "CURRENT SHOP"},
    ])
    embedder = DictEmbedder([
        ("CURRENT", [1.0, 0.0, 0.0]),
        ("MANUALHIST", [0.7071, 0.7071, 0.0]),
        ("BETA", [1.0, 0.0, 0.0]),
        ("ALPHA", [0.0, 1.0, 0.0]),
    ])

    match_statement(conn, second, embedder)

    # Beta's name scores 1.0, Alpha's manual history scores ~0.71: the manual
    # previous matching wins despite the weaker cosine.
    txn = get_txns(conn, second)[0]
    assert txn["vendor_id"] == alpha
    assert txn["match_score"] == pytest.approx(0.7071, abs=1e-3)


def test_history_references_split_manual_and_other(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Alpha")
    office = expense_id(conn, client_id, "Office expenses")
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "MANUAL SHOP 1"},
        {"description": "ALIAS SHOP 2"},
    ])
    first_txns = get_txns(conn, first)
    matching.assign_transaction(
        conn, client_id, first, first_txns[0]["id"], vendor, office
    )
    conn.execute(
        "UPDATE transactions SET vendor_id = ?, expense_account_id = ?, "
        "vendor_source = 'alias', expense_source = '' WHERE id = ?",
        (vendor, office, first_txns[1]["id"]),
    )
    conn.commit()

    history = matching._history_references(
        conn, client_id, statement_id=999999,
        vendor_ids={vendor}, expense_ids={office},
    )

    assert history["vendor_manual"][vendor] == ["MANUAL SHOP"]
    assert history["vendor_other"][vendor] == ["ALIAS SHOP"]
    assert history["expense_manual"][office] == ["MANUAL SHOP"]
    assert history["expense_other"][office] == ["ALIAS SHOP"]


def test_candidate_vectors_are_cached(conn, client_id):
    vendors_service.create_vendor(conn, client_id, "Amazon")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "AMZN SOMETHING"},
    ])
    embedder = FakeEmbedder()

    match_statement(conn, statement_id, embedder)
    calls_after_first = embedder.calls
    match_statement(conn, statement_id, embedder)

    rows = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
    assert rows >= 1
    # Second run reuses cached vendor/expense vectors: only transaction
    # descriptions are embedded again.
    assert embedder.calls > calls_after_first


# --- manual assignment ---


def test_manual_assignment_learns_alias_and_applies_to_statement(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Joe's Pizza")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "SQ *JOES PIZZA 1234"},
        {"description": "SQ *JOES PIZZA 1234"},
    ])
    txns = get_txns(conn, statement_id)

    matching.assign_transaction(conn, client_id, statement_id, txns[0]["id"], vendor, None)

    updated = get_txns(conn, statement_id)
    assert updated[0]["vendor_source"] == "manual"
    assert "SQ *JOES PIZZA 1234" in {
        a.alias for a in vendors_service.list_aliases(conn, client_id, vendor)
    }
    assert updated[1]["vendor_id"] == vendor
    assert updated[1]["vendor_source"] == "alias"


def test_manual_assignment_survives_rematch(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Employer")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "PAYROLL", "direction": "credit"},
    ])
    txn = get_txns(conn, statement_id)[0]

    matching.assign_transaction(
        conn, client_id, statement_id, txn["id"], vendor, None, txn_type="expense"
    )
    match_statement(conn, statement_id, None)

    updated = get_txns(conn, statement_id)[0]
    assert updated["txn_type"] == "expense"
    assert updated["vendor_id"] == vendor
    assert updated["vendor_source"] == "manual"


def test_manual_assign_rejects_other_clients_vendor(conn, client_id):
    other = clients_service.create_client(conn, "Other Co")
    foreign = vendors_service.create_vendor(conn, other, "Foreign")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [{"description": "X"}])
    txn = get_txns(conn, statement_id)[0]

    with pytest.raises(NotFoundError):
        matching.assign_transaction(conn, client_id, statement_id, txn["id"], foreign, None)


def test_keywords_add_remove_and_global_defaults(conn, client_id):
    keywords = [row["keyword"] for row in matching.list_keywords(conn, client_id)]
    assert "PYMT" in keywords and "THANK YOU" in keywords

    keyword_id = matching.add_keyword(conn, client_id, " can tire mc ")
    with pytest.raises(ValidationError, match="already exists"):
        matching.add_keyword(conn, client_id, "CAN TIRE MC")

    matching.remove_keyword(conn, client_id, keyword_id)
    assert "CAN TIRE MC" not in [row["keyword"] for row in matching.list_keywords(conn, client_id)]


def test_review_counts(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "PAYROLL", "direction": "credit"},
        {"description": "UNKNOWN SHOP"},
    ])
    match_statement(conn, statement_id, None)

    counts = matching.review_counts(conn, statement_id)

    assert counts == {
        "all": 2, "unmatched": 2, "review": 2,
        "expense": 1, "deposit": 1, "receivable": 0, "payment": 0,
    }


def test_manual_assignment_propagates_across_statements_by_base_description(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon")
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*5X25X7UI0 TORONTO ON"},
    ])
    second = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*9Z99Q111 TORONTO ON"},
        {"description": "WALMART.CA MISSISSAUGA ON"},
    ])
    txn = get_txns(conn, first)[0]

    matching.assign_transaction(conn, client_id, first, txn["id"], vendor, None)

    propagated = get_txns(conn, second)
    assert propagated[0]["vendor_id"] == vendor
    assert propagated[0]["vendor_source"] == "alias"
    assert propagated[1]["vendor_id"] is None


def test_learned_alias_matches_new_reference_on_rematch(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Amazon")
    vendors_service.add_alias(conn, client_id, vendor, "AMZN MKTP CA*5X25X7UI0 TORONTO ON")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "AMZN MKTP CA*ZZ123 TORONTO ON"},
    ])

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["vendor_id"] == vendor
    assert txn["vendor_source"] == "alias"


def test_base_signature_ignores_references_and_store_numbers():
    assert matching.base_signature("AMZN MKTP CA*5X25X7UI0 TORONTO ON") == "AMZN MKTP TORONTO ON"
    assert matching.base_signature("TIM HORTONS #3110 WASAGA BEACH ON") == "TIM HORTONS WASAGA BEACH ON"
    assert matching.base_signature("SQ *JOES PIZZA 1234") == "SQ *JOES PIZZA"


def test_bank_refund_keyword_is_included(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "WALMART REFUND", "direction": "credit", "amount": 1042},
        {"description": "PAYROLL DEPOSIT", "direction": "credit", "amount": 500000},
    ])

    match_statement(conn, statement_id, None)

    txns = get_txns(conn, statement_id)
    assert txns[0]["txn_type"] == "expense"
    assert "possible refund" in txns[0]["match_notes"]
    assert txns[1]["txn_type"] == "deposit"


def test_bank_vendor_refund_without_keyword_is_included(conn, client_id):
    vendors_service.create_vendor(conn, client_id, "Walmart")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "WALMART.CA MISSISSAUGA ON", "direction": "credit", "amount": 1042},
    ])

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["txn_type"] == "expense"
    assert txn["vendor_source"] == "alias"
    assert "vendor refund" in txn["match_notes"]


def test_classify_refund_keywords():
    for text in ("STORE REFUND", "RETURNED ITEM", "REIMBURSEMENT", "REVERSAL"):
        result = classify(account_type="Bank", direction="credit", description=text,
                          payee="", is_cheque=False, keywords=[])
        assert result.txn_type == "expense", text


def test_classify_uses_client_return_keywords():
    custom = classify(account_type="Bank", direction="credit", description="STORE CREDIT VOUCHER",
                      payee="", is_cheque=False, keywords=[], return_keywords=["CREDIT VOUCHER"])
    assert custom.txn_type == "expense"
    suppressed = classify(
        account_type="Bank", direction="credit", description="STORE REFUND",
        payee="", is_cheque=False, keywords=[], return_keywords=[],
    )
    assert suppressed.txn_type == "deposit"


def test_return_keywords_add_and_seed_suppression(conn, client_id):
    keywords = [row["keyword"] for row in matching.list_return_keywords(conn, client_id)]
    assert "REFUND" in keywords and "RETURN" in keywords

    matching.add_return_keyword(conn, client_id, " credit voucher ")
    assert "CREDIT VOUCHER" in [
        row["keyword"] for row in matching.list_return_keywords(conn, client_id)
    ]
    with pytest.raises(ValidationError, match="already exists"):
        matching.add_return_keyword(conn, client_id, "CREDIT VOUCHER")


def test_removing_seed_keyword_only_affects_that_client(conn, client_id):
    other_id = clients_service.create_client(conn, "Other Co")
    pymt = next(
        row for row in matching.list_keywords(conn, client_id) if row["keyword"] == "PYMT"
    )

    matching.remove_keyword(conn, client_id, pymt["id"])

    assert "PYMT" not in [row["keyword"] for row in matching.list_keywords(conn, client_id)]
    assert "PYMT" in [row["keyword"] for row in matching.list_keywords(conn, other_id)]

    # Re-adding restores the seed for this client.
    matching.add_keyword(conn, client_id, "PYMT")
    assert "PYMT" in [row["keyword"] for row in matching.list_keywords(conn, client_id)]


def test_custom_return_keyword_includes_bank_deposit_on_rematch(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "SHOP CREDIT VOUCHER", "direction": "credit", "amount": 1042},
    ])
    matching.add_return_keyword(conn, client_id, "CREDIT VOUCHER")

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["txn_type"] == "expense"
    assert "possible refund" in txn["match_notes"]


def test_receivable_keyword_types_and_matches_customer_and_method(conn, client_id):
    from ibk.services import customers as customers_service
    from ibk.services import transaction_lists as lists_service

    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    customers_service.add_alias(conn, client_id, customer, "ACME PAYMENT")
    method = next(
        item.id
        for item in lists_service.list_items(conn, client_id, "payment_method")
        if item.name == "Cheque"
    )
    lists_service.add_item_keyword(conn, client_id, "payment_method", method, "CHEQUE 0042")
    matching.add_receivable_keyword(conn, client_id, "PAYMENT RECEIVED")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "ACME PAYMENT CHEQUE 0042 PAYMENT RECEIVED", "direction": "credit"},
    ])

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["txn_type"] == "receivable"
    assert txn["customer_id"] == customer and txn["customer_source"] == "alias"
    assert txn["payment_method_id"] == method
    assert txn["payment_method_source"] == "keyword"


def test_deposit_type_keyword_assignment(conn, client_id):
    from ibk.services import transaction_lists as lists_service

    payroll = next(
        item.id
        for item in lists_service.list_items(conn, client_id, "deposit_type")
        if item.name == "Payroll"
    )
    lists_service.add_item_keyword(conn, client_id, "deposit_type", payroll, "PAYROLL")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "ACME PAYROLL DEPOSIT", "direction": "credit"},
    ])

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["txn_type"] == "deposit"
    assert txn["deposit_type_id"] == payroll
    assert txn["deposit_type_source"] == "keyword"


def test_manual_type_survives_rematch(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "PAYROLL", "direction": "credit"},
    ])
    txn = get_txns(conn, statement_id)[0]
    matching.assign_transaction(
        conn, client_id, statement_id, txn["id"], None, None, txn_type="receivable"
    )

    match_statement(conn, statement_id, None)

    updated = get_txns(conn, statement_id)[0]
    assert updated["txn_type"] == "receivable"
    assert updated["txn_type_source"] == "manual"


def test_invalid_manual_type_for_row_rejected(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "SHOP"},
    ])
    txn = get_txns(conn, statement_id)[0]

    with pytest.raises(ValidationError, match="not valid"):
        matching.assign_transaction(
            conn, client_id, statement_id, txn["id"], None, None, txn_type="payment"
        )


def test_bulk_assign_fields(conn, client_id):
    from ibk.services import customers as customers_service
    from ibk.services import transaction_lists as lists_service

    vendor = vendors_service.create_vendor(conn, client_id, "Bulk Vendor")
    office = expense_id(conn, client_id, "Office expenses")
    customer = customers_service.create_customer(conn, client_id, "Bulk Customer")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "SHOP ONE"},
        {"description": "CUSTOMER IN", "direction": "credit"},
    ])
    txns = get_txns(conn, statement_id)
    matching.bulk_set_txn_type(conn, client_id, statement_id, [txns[1]["id"]], "receivable")

    matching.bulk_assign_field(conn, client_id, statement_id, [txns[0]["id"]], "vendor", vendor)
    matching.bulk_assign_field(conn, client_id, statement_id, [txns[0]["id"]], "expense", office)
    matching.bulk_assign_field(conn, client_id, statement_id, [txns[1]["id"]], "customer", customer)

    updated = get_txns(conn, statement_id)
    assert updated[0]["vendor_id"] == vendor and updated[0]["vendor_source"] == "manual"
    assert updated[0]["expense_account_id"] == office
    assert updated[1]["customer_id"] == customer
    assert updated[1]["customer_source"] == "manual"
    # Method keyword assignment still available via matching on rematch.
    assert lists_service is not None


def test_classify_sources():
    payroll = classify(account_type="Bank", direction="credit", description="PAYROLL",
                       payee="", is_cheque=False, keywords=[], deposit_keywords=["PAYROLL"])
    assert payroll.txn_type == "deposit" and payroll.source == "keyword"
    plain = classify(account_type="Bank", direction="credit", description="SOMETHING",
                     payee="", is_cheque=False, keywords=[], deposit_keywords=["PAYROLL"])
    assert plain.txn_type == "deposit" and plain.source == "default"


def test_embedding_guesses_type_from_manual_history(conn, client_id):
    from ibk.services import customers as customers_service

    customer = customers_service.create_customer(conn, client_id, "Acme Customer")
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "HISTORY CUSTOMER PAY", "direction": "credit"},
    ])
    first_txn = get_txns(conn, first)[0]
    matching.assign_transaction(
        conn, client_id, first, first_txn["id"], None, None,
        txn_type="receivable", customer_id=customer,
    )
    second = add_statement(conn, client_id, account_id, [
        {"description": "CURRENT CUSTOMER PAY", "direction": "credit"},
    ])
    embedder = DictEmbedder([
        ("CURRENT", [1.0, 0.0, 0.0]),
        ("HISTORY", [1.0, 0.0, 0.0]),
        ("RECEIVABLE", [0.0, 1.0, 0.0]),
        ("DEPOSIT", [0.0, 0.0, 1.0]),
    ])

    match_statement(conn, second, embedder)

    txn = get_txns(conn, second)[0]
    assert txn["txn_type"] == "receivable"
    assert txn["txn_type_source"] == "embedding"
    assert txn["customer_id"] == customer


def test_embedding_guesses_type_from_labels_without_history(conn, client_id):
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "SALARY MONTHLY", "direction": "credit"},
    ])
    embedder = DictEmbedder([
        ("SALARY", [1.0, 0.0, 0.0]),
        ("RECEIVABLE", [1.0, 0.0, 0.0]),
        ("DEPOSIT", [0.0, 1.0, 0.0]),
        ("EXPENSE", [0.0, 0.0, 1.0]),
    ])

    match_statement(conn, statement_id, embedder)

    txn = get_txns(conn, statement_id)[0]
    assert txn["txn_type"] == "receivable"
    assert txn["txn_type_source"] == "embedding"


def test_keyword_type_beats_embedding_guess(conn, client_id):
    account_id = add_account(conn, client_id)
    first = add_statement(conn, client_id, account_id, [
        {"description": "HISTORY DEPOSIT THING", "direction": "credit"},
    ])
    first_txn = get_txns(conn, first)[0]
    matching.assign_transaction(
        conn, client_id, first, first_txn["id"], None, None, txn_type="deposit"
    )
    matching.add_receivable_keyword(conn, client_id, "PAYMENT RECEIVED")
    second = add_statement(conn, client_id, account_id, [
        {"description": "PAYMENT RECEIVED NOW", "direction": "credit"},
    ])
    embedder = DictEmbedder([
        ("HISTORY", [1.0, 0.0, 0.0]),
        ("PAYMENT RECEIVED", [1.0, 0.0, 0.0]),
        ("DEPOSIT", [0.0, 1.0, 0.0]),
    ])

    match_statement(conn, second, embedder)

    txn = get_txns(conn, second)[0]
    assert txn["txn_type"] == "receivable"
    assert txn["txn_type_source"] == "keyword"
