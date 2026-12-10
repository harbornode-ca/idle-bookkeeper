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
    "JANUARY": 1,
    "FEBRUARY": 2,
    "MARCH": 3,
    "APRIL": 4,
    "JUNE": 6,
    "JULY": 7,
    "AUGUST": 8,
    "SEPTEMBER": 9,
    "OCTOBER": 10,
    "NOVEMBER": 11,
    "DECEMBER": 12,
}

_MONTH_DAY = re.compile(
    r"^\s*([A-Za-z]{3,9})\.?\s*(\d{1,2})(?:\s*[/,]?\s*(\d{4}|\d{2}))?\s*$"
)
_DAY_MONTH = re.compile(r"^\s*(\d{2})/(\d{2})\s*$")
_AMOUNT = re.compile(r"^\(?-?\$?-?\d{1,3}(?:,\d{3})*\.\d{2}\)?$|^\(?-?\$?-?\d+\.\d{2}\)?$")


class ExtractionError(Exception):
    pass


def format_money_cents(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}${cents // 100:,}.{cents % 100:02d}"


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


# --- Amounts written in words (cheques) and written dates ---

_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_SCALES = {"thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000}
_FRACTION = re.compile(r"(\d{1,2})\s*/\s*100\b")
_CENTS_WORDS = re.compile(r"\band\s+(.+?)\s+cents?\b")


def _words_value(tokens: list[str]) -> int | None:
    total = 0
    current = 0
    seen = False
    for token in tokens:
        if token.isdigit():
            current += int(token)
            seen = True
        elif token in _NUMBER_WORDS:
            current += _NUMBER_WORDS[token]
            seen = True
        elif token == "hundred":
            current = (current or 1) * 100
            seen = True
        elif token in _SCALES:
            total += (current or 1) * _SCALES[token]
            current = 0
            seen = True
        else:
            return None
    return total + current if seen else None


def parse_amount_words(text: str) -> int | None:
    """Cents for an amount written in words, e.g. 'One thousand two hundred
    forty-three and 99/100 dollars'. None when it cannot be read."""
    if not text or not text.strip():
        return None
    lowered = text.lower().replace("-", " ").replace("$", " ").replace(",", " ")
    lowered = re.sub(r"[^a-z0-9/\s]", " ", lowered)

    fraction = 0
    match = _FRACTION.search(lowered)
    if match:
        fraction = int(match.group(1))
        lowered = lowered[: match.start()] + " " + lowered[match.end() :]
    else:
        cents_match = _CENTS_WORDS.search(lowered)
        if cents_match:
            cents_value = _words_value(cents_match.group(1).split())
            if cents_value is None or cents_value > 99:
                return None
            fraction = cents_value
            lowered = lowered[: cents_match.start()] + " " + lowered[cents_match.end() :]

    tokens = [
        token
        for token in lowered.split()
        if token not in {"dollar", "dollars", "cent", "cents", "only", "and", "the"}
    ]
    dollars = _words_value(tokens)
    if dollars is None:
        return None
    return dollars * 100 + fraction


_FULL_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "december": 12,
}
_MONTH_NAMES = {**MONTHS, **{name.upper(): num for name, num in _FULL_MONTHS.items()}}
_ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_MONTH_FIRST = re.compile(
    r"^([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:\s*,)?\s*(\d{4}|\d{2})?\s*$"
)
_DAY_FIRST = re.compile(
    r"^(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?(?:\s*,)?\s*(\d{4}|\d{2})?\s*$"
)
_NUMERIC_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")


def _full_year(value: str | None) -> int | None:
    if value is None:
        return None
    year = int(value)
    return year + 2000 if year < 100 else year


def parse_written_date(
    text: str,
    date_format: str = "auto",
    reference_dates: list[date] | None = None,
) -> tuple[date | None, bool]:
    """Parse a written cheque date. Returns (date, ambiguous).

    Year-less dates take their year from the nearest reference date (a statement
    period boundary). Ambiguous numeric dates (both parts <= 12) use the
    account's format, defaulting to day/month, and report ambiguous=True.
    """
    cleaned = " ".join((text or "").split()).strip(" .")
    if not cleaned:
        return None, False

    def with_year(month: int, day: int, year: int | None) -> date | None:
        if year is None:
            if not reference_dates:
                return None
            candidates = []
            for ref in reference_dates:
                for candidate_year in (ref.year - 1, ref.year, ref.year + 1):
                    try:
                        candidates.append(date(candidate_year, month, day))
                    except ValueError:
                        continue
            if not candidates:
                return None
            return min(candidates, key=lambda c: min(abs((c - r).days) for r in reference_dates))
        try:
            return date(year, month, day)
        except ValueError:
            return None

    compact = re.fullmatch(r"(\d{8})", cleaned.replace(" ", ""))
    if compact:
        digits = compact.group(1)
        if digits[:2] in {"19", "20"}:
            year, month, day = int(digits[:4]), int(digits[4:6]), int(digits[6:8])
        else:
            day, month, year = int(digits[:2]), int(digits[2:4]), int(digits[4:8])
        return with_year(month, day, year), False

    iso = _ISO_DATE.match(cleaned)
    if iso:
        year, month, day = (int(part) for part in iso.groups())
        return with_year(month, day, year), False

    numeric = _NUMERIC_DATE.match(cleaned.replace(" ", ""))
    if numeric:
        first, second = int(numeric.group(1)), int(numeric.group(2))
        year = _full_year(numeric.group(3))
        ambiguous = False
        if first > 12 and second <= 12:
            day, month = first, second
        elif second > 12 and first <= 12:
            month, day = first, second
        elif date_format == "MM/DD":
            month, day = first, second
        elif date_format == "DD/MM":
            day, month = first, second
        else:
            day, month = first, second
            ambiguous = first != second
        return with_year(month, day, year), ambiguous

    month_first = _MONTH_FIRST.match(cleaned)
    if month_first and month_first.group(1).upper() in _MONTH_NAMES:
        month = _MONTH_NAMES[month_first.group(1).upper()]
        return with_year(month, int(month_first.group(2)), _full_year(month_first.group(3))), False

    day_first = _DAY_FIRST.match(cleaned)
    if day_first and day_first.group(2).upper() in _MONTH_NAMES:
        month = _MONTH_NAMES[day_first.group(2).upper()]
        return with_year(month, int(day_first.group(1)), _full_year(day_first.group(3))), False

    return None, False
