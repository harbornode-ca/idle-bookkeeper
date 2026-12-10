from datetime import date

import pytest

from ibk.services.extraction.parsing import (
    ExtractionError,
    parse_day_month,
    parse_money_cents,
    parse_month_day,
    parse_period,
    resolve_date,
)


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("1,243.99", 124399),
        ("$34.56", 3456),
        ("-$548.84", -54884),
        ("-$6,390.00", -639000),
        ("(19.00)", -1900),
        ("0.00", 0),
    ],
)
def test_money_parses_to_cents(text, cents):
    assert parse_money_cents(text) == cents


def test_money_rejects_non_amounts():
    with pytest.raises(ExtractionError):
        parse_money_cents("twelve dollars")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("AUG29", (8, 29, None)),
        ("SEP05", (9, 5, None)),
        ("AUG 29/25", (8, 29, 2025)),
        ("Sept. 26, 2026", (9, 26, 2026)),
    ],
)
def test_printed_month_day_forms(text, expected):
    assert parse_month_day(text) == expected


def test_day_month_form_returns_month_then_day():
    assert parse_day_month("25/09") == (9, 25)


def test_year_comes_from_the_statement_period():
    start, end = date(2025, 8, 29), date(2025, 9, 29)

    assert resolve_date(8, 29, start, end) == date(2025, 8, 29)
    assert resolve_date(9, 5, start, end) == date(2025, 9, 5)


def test_year_rollover_across_new_year():
    start, end = date(2024, 12, 31), date(2025, 1, 31)

    assert resolve_date(12, 31, start, end) == date(2024, 12, 31)
    assert resolve_date(1, 6, start, end) == date(2025, 1, 6)


def test_period_with_year_on_both_ends():
    assert parse_period("AUG 29/25", "SEP 29/25") == (date(2025, 8, 29), date(2025, 9, 29))


def test_period_without_year_is_an_error():
    with pytest.raises(ExtractionError):
        parse_period("AUG 29", "SEP 29")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("June 26, 2026", (6, 26, 2026)),
        ("September 5, 2026", (9, 5, 2026)),
        ("SEPTEMBER 05 2026", (9, 5, 2026)),
    ],
)
def test_full_month_names(text, expected):
    assert parse_month_day(text) == expected


def test_period_with_full_month_names():
    assert parse_period("June 26, 2026", "July 25, 2026") == (
        date(2026, 6, 26),
        date(2026, 7, 25),
    )


def test_format_money_cents():
    from ibk.services.extraction.parsing import format_money_cents

    assert format_money_cents(116292) == "$1,162.92"
    assert format_money_cents(-2599) == "-$25.99"
    assert format_money_cents(500) == "$5.00"
    assert format_money_cents(0) == "$0.00"
