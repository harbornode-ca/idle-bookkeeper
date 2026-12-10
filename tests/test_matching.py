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


def test_bank_credit_is_a_deposit_and_excluded():
    result = classify(account_type="Bank", direction="credit", description="PAYROLL",
                      payee="", is_cheque=False, keywords=[])
    assert result.excluded and result.reason == "deposit"


def test_bank_debit_payment_keyword_is_excluded():
    result = classify(account_type="Bank", direction="debit", description="CAN TIRE MC PAYMENT",
                      payee="", is_cheque=False, keywords=["PAYMENT"])
    assert result.excluded and result.reason == "payment_keyword"


def test_credit_payment_is_excluded_but_refund_is_flagged():
    payment = classify(account_type="Credit", direction="credit",
                       description="PYMT MONEY ACCOUNT 7032", payee="", is_cheque=False,
                       keywords=["PYMT", "MONEY ACCOUNT"])
    assert payment.excluded and payment.reason == "payment_keyword"

    refund = classify(account_type="Credit", direction="credit",
                      description="AMAZON.CA REFUND", payee="", is_cheque=False, keywords=["PYMT"])
    assert not refund.excluded and "possible refund" in refund.note


def test_cheques_are_always_included():
    result = classify(account_type="Bank", direction="debit", description="PAYMENT",
                      payee="Somebody", is_cheque=True, keywords=["PAYMENT"])
    assert not result.excluded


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


def test_bank_deposits_and_card_payments_are_excluded(conn, client_id):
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
    assert [t["excluded"] for t in bank_txns] == [1, 1]
    assert bank_txns[0]["exclude_reason"] == "deposit"
    assert credit_txns[0]["excluded"] == 1
    assert credit_txns[1]["excluded"] == 0
    assert "possible refund" in credit_txns[1]["match_notes"]
    assert credit_txns[2]["excluded"] == 0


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

    matching.assign_transaction(conn, client_id, statement_id, txns[0]["id"], vendor, None, True)

    updated = get_txns(conn, statement_id)
    assert updated[0]["vendor_source"] == "manual"
    assert "SQ *JOES PIZZA 1234" in {
        a.alias for a in vendors_service.list_aliases(conn, client_id, vendor)
    }
    assert updated[1]["vendor_id"] == vendor
    assert updated[1]["vendor_source"] == "alias"


def test_manual_include_survives_rematch(conn, client_id):
    vendor = vendors_service.create_vendor(conn, client_id, "Employer")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "PAYROLL", "direction": "credit"},
    ])
    txn = get_txns(conn, statement_id)[0]

    matching.assign_transaction(conn, client_id, statement_id, txn["id"], vendor, None, True)
    match_statement(conn, statement_id, None)

    updated = get_txns(conn, statement_id)[0]
    assert updated["excluded"] == 0
    assert updated["vendor_id"] == vendor
    assert updated["vendor_source"] == "manual"


def test_manual_assign_rejects_other_clients_vendor(conn, client_id):
    other = clients_service.create_client(conn, "Other Co")
    foreign = vendors_service.create_vendor(conn, other, "Foreign")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [{"description": "X"}])
    txn = get_txns(conn, statement_id)[0]

    with pytest.raises(NotFoundError):
        matching.assign_transaction(conn, client_id, statement_id, txn["id"], foreign, None, True)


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

    assert counts == {"all": 2, "unmatched": 1, "review": 1, "excluded": 1}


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

    matching.assign_transaction(conn, client_id, first, txn["id"], vendor, None, True)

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
    assert txns[0]["excluded"] == 0
    assert "possible refund" in txns[0]["match_notes"]
    assert txns[1]["excluded"] == 1
    assert txns[1]["exclude_reason"] == "deposit"


def test_bank_vendor_refund_without_keyword_is_included(conn, client_id):
    vendors_service.create_vendor(conn, client_id, "Walmart")
    account_id = add_account(conn, client_id)
    statement_id = add_statement(conn, client_id, account_id, [
        {"description": "WALMART.CA MISSISSAUGA ON", "direction": "credit", "amount": 1042},
    ])

    match_statement(conn, statement_id, None)

    txn = get_txns(conn, statement_id)[0]
    assert txn["excluded"] == 0
    assert txn["vendor_source"] == "alias"
    assert "vendor refund" in txn["match_notes"]


def test_classify_refund_keywords():
    for text in ("STORE REFUND", "RETURNED ITEM", "REIMBURSEMENT", "REVERSAL"):
        result = classify(account_type="Bank", direction="credit", description=text,
                          payee="", is_cheque=False, keywords=[])
        assert not result.excluded, text
