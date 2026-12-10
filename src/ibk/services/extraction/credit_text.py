from __future__ import annotations

import re
from dataclasses import dataclass

from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
from ibk.services.extraction.parsing import (
    ExtractionError,
    parse_day_month,
    parse_money_cents,
    parse_period,
    resolve_date,
)

_ROW_START = re.compile(r"^(\d{2}/\d{2})\s+(\d{2}/\d{2})\s+(.*)$")
_ROW_END = re.compile(r"^(.*?)\s*(-?\$[\d,]+\.\d{2})$")
_AMOUNT_ONLY = re.compile(r"^-?\$[\d,]+\.\d{2}$")
_FOREIGN_DETAIL = re.compile(r"^\d[\d,]*\.\d{2}\s+[A-Z]{3}\b")
_PERIOD = re.compile(
    r"Statement period:\s*([A-Za-z]{3,9}\.?\s*\d{1,2},\s*\d{4})\s*-\s*"
    r"([A-Za-z]{3,9}\.?\s*\d{1,2},\s*\d{4})"
)
_MONEY = r"(-?\$[\d,]+\.\d{2})"


@dataclass(frozen=True)
class CardPage:
    page_no: int
    text: str
    rows: str


def is_card_statement_page(text: str) -> bool:
    return "Account summary" in text or "Statement details" in text


def starts_card_statement(text: str) -> bool:
    return "Account summary" in text


def build_card_statement(pages: list[CardPage]) -> ParsedStatement:
    statement = ParsedStatement(source="text")
    for page in pages:
        statement.pages.append(page.page_no)
        if starts_card_statement(page.text):
            _parse_summary(page.text, statement)
        _parse_rows(page.rows, statement, page.page_no)

    if statement.period_start is None or statement.period_end is None:
        raise ExtractionError("Card statement period not found")

    for txn in statement.transactions:
        month, day = parse_day_month(txn.printed_date)
        txn.txn_date = resolve_date(month, day, statement.period_start, statement.period_end)
        txn.direction = "credit" if txn.amount_cents < 0 else "debit"
        txn.amount_cents = abs(txn.amount_cents)
    return statement


def _parse_summary(text: str, statement: ParsedStatement) -> None:
    period = _PERIOD.search(text)
    if period:
        statement.period_start, statement.period_end = parse_period(
            period.group(1), period.group(2)
        )

    previous = re.search(r"Previous Balance\s+" + _MONEY, text)
    closing = re.search(r"Statement Balance\s+" + _MONEY, text)
    purchases = re.search(r"\+ Purchases\s+" + _MONEY, text)
    payments = re.search(r"- Payments.*?" + _MONEY, text)
    other = re.search(r"- Other credits\s+" + _MONEY, text)

    if previous:
        statement.opening_cents = parse_money_cents(previous.group(1))
    if closing:
        statement.closing_cents = parse_money_cents(closing.group(1))
    if purchases:
        statement.debit_total_cents = parse_money_cents(purchases.group(1))
    if payments:
        total = abs(parse_money_cents(payments.group(1)))
        if other:
            total += abs(parse_money_cents(other.group(1)))
        statement.credit_total_cents = total


def _parse_rows(text: str, statement: ParsedStatement, page_no: int) -> None:
    # A row starts with two dates. Its amount is on the same line, or on a later
    # line for foreign-currency purchases (the amount line stands alone).
    pending: ParsedTransaction | None = None
    last: ParsedTransaction | None = None
    continuation: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        start = _ROW_START.match(line)
        if start:
            txn_date, _posting, rest = start.groups()
            ending = _ROW_END.match(rest)
            if ending:
                last = _row(txn_date, ending.group(1), ending.group(2), "", page_no)
                statement.transactions.append(last)
                pending, continuation = None, []
            else:
                pending = _row(txn_date, rest, None, "", page_no)
                continuation = []
            continue

        if pending is None:
            # A foreign-currency detail line can follow a row whose amount is already printed.
            if last is not None and _FOREIGN_DETAIL.match(line):
                last.reference = line
            continue

        if _AMOUNT_ONLY.match(line):
            pending.amount_cents = parse_money_cents(line)
            pending.reference = " ".join(continuation)
            statement.transactions.append(pending)
            pending, continuation = None, []
            continue

        ending = _ROW_END.match(line)
        if ending:
            pending.description = f"{pending.description} {ending.group(1)}".strip()
            pending.amount_cents = parse_money_cents(ending.group(2))
            pending.reference = " ".join(continuation)
            statement.transactions.append(pending)
            pending, continuation = None, []
        else:
            continuation.append(line)

    if pending is not None:
        raise ExtractionError(f"A transaction on page {page_no} has no amount")


def _row(
    txn_date: str, description: str, amount: str | None, reference: str, page_no: int
) -> ParsedTransaction:
    return ParsedTransaction(
        printed_date=txn_date,
        description=description.strip(),
        direction="debit",
        amount_cents=parse_money_cents(amount) if amount is not None else 0,
        reference=reference,
        page_no=page_no,
    )
