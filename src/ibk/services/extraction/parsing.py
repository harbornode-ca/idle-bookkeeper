from __future__ import annotations

import re
from datetime import date

MONTHS = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "SEPT": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

_MONTH_DAY = re.compile(
    r"^\s*([A-Za-z]{3,4})\.?\s*(\d{1,2})(?:\s*[/,]?\s*(\d{4}|\d{2}))?\s*$"
)
_DAY_MONTH = re.compile(r"^\s*(\d{2})/(\d{2})\s*$")
_AMOUNT = re.compile(r"^\(?-?\$?-?\d{1,3}(?:,\d{3})*\.\d{2}\)?$|^\(?-?\$?-?\d+\.\d{2}\)?$")


class ExtractionError(Exception):
    pass


def parse_money_cents(text: str) -> int:
    value = text.strip().replace(" ", "")
    negative = value.startswith("-") or value.startswith("(") or value.endswith(")")
    digits = value.replace("$", "").replace(",", "").strip("-()")
    if not re.fullmatch(r"\d+\.\d{2}", digits):
        raise ExtractionError(f"Not an amount: {text!r}")
    cents = int(digits.replace(".", ""))
    return -cents if negative else cents


def is_amount(text: str) -> bool:
    return bool(_AMOUNT.match(text.strip()))


def parse_month_day(text: str) -> tuple[int, int, int | None]:
    match = _MONTH_DAY.match(text)
    if not match or match.group(1).upper() not in MONTHS:
        raise ExtractionError(f"Not a printed date: {text!r}")
    month = MONTHS[match.group(1).upper()]
    day = int(match.group(2))
    year = None
    if match.group(3):
        year = int(match.group(3))
        if year < 100:
            year += 2000
    return month, day, year


def parse_day_month(text: str) -> tuple[int, int]:
    match = _DAY_MONTH.match(text)
    if not match:
        raise ExtractionError(f"Not a dd/mm date: {text!r}")
    return int(match.group(2)), int(match.group(1))


def resolve_date(month: int, day: int, start: date, end: date) -> date:
    candidates = []
    for year in {start.year, end.year}:
        try:
            candidates.append(date(year, month, day))
        except ValueError:
            continue
    if not candidates:
        raise ExtractionError(f"Invalid date {month}/{day}")

    def distance(candidate: date) -> int:
        if start <= candidate <= end:
            return 0
        return min(abs((candidate - start).days), abs((candidate - end).days))

    return min(candidates, key=distance)


def parse_period(start_text: str, end_text: str) -> tuple[date, date]:
    start_month, start_day, start_year = parse_month_day(start_text)
    end_month, end_day, end_year = parse_month_day(end_text)
    if start_year is None:
        start_year = end_year
    if end_year is None:
        end_year = start_year
    if start_year is None:
        raise ExtractionError("Statement period has no year")
    return date(start_year, start_month, start_day), date(end_year, end_month, end_day)
