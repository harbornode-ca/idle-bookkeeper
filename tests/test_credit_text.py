from pathlib import Path

import pytest

from ibk.services.extraction.pipeline import extract_document
from ibk.services.extraction.reconcile import describe, is_reconciled, reconcile

SAMPLE = Path(__file__).resolve().parents[1] / "testing" / "credit-statement.pdf"

pytestmark = pytest.mark.skipif(not SAMPLE.exists(), reason="credit-statement.pdf not present")


@pytest.fixture(scope="module")
def statement():
    result = extract_document(SAMPLE, "Credit", None)
    assert len(result.statements) == 1
    return result.statements[0]


def test_statement_period_and_summary(statement):
    assert statement.period_start.isoformat() == "2026-09-26"
    assert statement.period_end.isoformat() == "2026-10-25"
    assert statement.opening_cents == 86630
    assert statement.closing_cents == -54884
    assert statement.debit_total_cents == 497486
    assert statement.credit_total_cents == 639000


def test_pages_recorded(statement):
    assert statement.pages == [1, 2, 3, 4, 5]


def test_statement_reconciles(statement):
    checks = reconcile(statement, "Credit")

    assert is_reconciled(checks), describe(checks)


def test_payments_are_credits_and_purchases_are_debits(statement):
    payments = [t for t in statement.transactions if t.direction == "credit"]
    purchases = [t for t in statement.transactions if t.direction == "debit"]

    assert sum(t.amount_cents for t in payments) == 639000
    assert sum(t.amount_cents for t in purchases) == 497486
    assert all(t.amount_cents > 0 for t in statement.transactions)


def test_foreign_currency_row_keeps_its_detail(statement):
    row = next(t for t in statement.transactions if t.description.startswith("PORKBUN"))

    assert row.amount_cents == 1263
    assert row.reference == "8.71 USA 1.450057405"
    assert row.txn_date.isoformat() == "2026-09-25"


def test_dates_resolved_from_period(statement):
    dates = {t.txn_date.isoformat() for t in statement.transactions}

    assert min(dates) == "2026-09-25"
    assert max(dates) == "2026-10-22"


def test_full_month_name_period():
    from ibk.services.extraction.credit_text import CardPage, build_card_statement

    text = (
        "Account summary\n"
        "Previous Balance $866.30\n"
        "+ Purchases $10.00\n"
        "- Payments _ Thank you $0.00\n"
        "- Other credits $0.00\n"
        "Statement Balance $876.30\n"
        "Statement period: June 26, 2026 - July 25, 2026\n"
        "01/07 02/07 SOME STORE $10.00\n"
    )
    statement = build_card_statement([CardPage(1, text, text)])

    assert statement.period_start.isoformat() == "2026-06-26"
    assert statement.period_end.isoformat() == "2026-07-25"
    assert statement.transactions[0].txn_date.isoformat() == "2026-07-01"
