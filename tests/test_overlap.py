from datetime import date

from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
from ibk.services.extraction.pipeline import apply_overlap_rules


def statement(start, end, *dates):
    st = ParsedStatement(source="vision", period_start=start, period_end=end)
    st.transactions = [
        ParsedTransaction(printed_date="X", description="x", direction="debit",
                          amount_cents=100, txn_date=d)
        for d in dates
    ]
    return st


def web(*dates):
    st = ParsedStatement(source="web")
    st.transactions = [
        ParsedTransaction(printed_date="X", description=f"web {d}", direction="debit",
                          amount_cents=200, txn_date=d)
        for d in dates
    ]
    return st


def test_overlapping_statement_is_discarded_and_earlier_one_kept():
    first = statement(date(2025, 8, 29), date(2025, 9, 29))
    second = statement(date(2025, 9, 1), date(2025, 9, 30))

    result = apply_overlap_rules([first, second])

    assert first.discarded_reason == ""
    assert "Overlaps" in second.discarded_reason
    assert [s for s in result if s.source != "web"] == [first, second]


def test_adjacent_periods_do_not_overlap():
    first = statement(date(2025, 8, 29), date(2025, 9, 29))
    second = statement(date(2025, 9, 30), date(2025, 10, 29))

    apply_overlap_rules([first, second])

    assert second.discarded_reason == ""


def test_periods_sharing_only_a_boundary_day_do_not_overlap():
    before = statement(date(2025, 7, 31), date(2025, 8, 29))
    after = statement(date(2025, 8, 29), date(2025, 9, 29))

    apply_overlap_rules([before, after])

    assert after.discarded_reason == ""


def test_online_transactions_inside_a_statement_period_are_dropped():
    st = statement(date(2025, 8, 29), date(2025, 9, 29), date(2025, 9, 5))
    page = web(date(2025, 9, 17), date(2025, 9, 29), date(2025, 10, 2), date(2025, 11, 6))

    apply_overlap_rules([st, page])

    assert [t.txn_date for t in page.transactions] == [date(2025, 10, 2), date(2025, 11, 6)]


def test_online_transactions_are_kept_when_no_statement_covers_them():
    page = web(date(2025, 10, 2))

    apply_overlap_rules([page])

    assert len(page.transactions) == 1


def test_discarded_statement_does_not_claim_its_period_for_online_pages():
    first = statement(date(2025, 8, 29), date(2025, 9, 29))
    second = statement(date(2025, 9, 15), date(2025, 10, 15))
    page = web(date(2025, 10, 1))

    apply_overlap_rules([first, second, page])

    assert len(page.transactions) == 1
