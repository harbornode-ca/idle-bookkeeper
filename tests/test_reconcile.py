from datetime import date

from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
from ibk.services.extraction.reconcile import describe, is_reconciled, reconcile


def txn(direction, cents, day=date(2025, 8, 29)):
    return ParsedTransaction(
        printed_date="AUG29",
        description="x",
        direction=direction,
        amount_cents=cents,
        txn_date=day,
    )


def td_august() -> ParsedStatement:
    """AUG 29/25 - SEP 29/25 from the TD business chequing sample."""
    debits = [7859, 1449, 1581, 3169, 1354, 124399, 1900, 300]
    statement = ParsedStatement(
        source="vision",
        period_start=date(2025, 8, 29),
        period_end=date(2025, 9, 29),
        opening_cents=380915,
        closing_cents=238904,
        debit_count=8,
        debit_total_cents=142011,
        credit_count=0,
        credit_total_cents=0,
    )
    statement.transactions = [txn("debit", cents) for cents in debits]
    return statement


def test_td_august_statement_reconciles():
    statement = td_august()

    checks = reconcile(statement, "Bank")

    assert is_reconciled(checks)
    assert describe(checks) == "Reconciled"


def test_wrong_debit_total_is_reported():
    statement = td_august()
    statement.debit_total_cents = 142012

    checks = reconcile(statement, "Bank")

    assert not is_reconciled(checks)
    assert "debit total" in describe(checks)
    assert "$1,420.12" in describe(checks)


def test_missing_closing_balance_is_not_reconciled():
    statement = td_august()
    statement.closing_cents = None

    assert not is_reconciled(reconcile(statement, "Bank"))


def test_credit_statement_balance_moves_the_other_way():
    statement = ParsedStatement(
        source="text",
        period_start=date(2026, 9, 26),
        period_end=date(2026, 10, 25),
        opening_cents=86630,
        closing_cents=-54884,
        debit_total_cents=497486,
        credit_total_cents=639000,
    )
    statement.transactions = [txn("debit", 497486), txn("credit", 639000)]

    assert is_reconciled(reconcile(statement, "Credit"))


def test_summary_missing_is_not_reconciled():
    statement = ParsedStatement(source="vision", opening_cents=100, closing_cents=100)

    assert not is_reconciled(reconcile(statement, "Bank"))
