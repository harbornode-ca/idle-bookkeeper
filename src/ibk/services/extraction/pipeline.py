from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pdfplumber

from ibk.config import Config
from ibk.services.extraction import credit_text
from ibk.services.extraction.models import (
    ExtractionResult,
    PageRecord,
    ParsedStatement,
    ParsedTransaction,
)
from ibk.services.extraction.parsing import (
    ExtractionError,
    parse_money_cents,
    parse_month_day,
    parse_period,
    resolve_date,
)
from ibk.services.extraction.vision import VisionClient, render_pages

Extractor = Callable[[Path, str], ExtractionResult]

# Transaction rows sit left of the summary panel on card statements.
TRANSACTION_COLUMN_RATIO = 0.625


def make_extractor(config: Config) -> Extractor:
    vision = None
    if config.api_key and config.ocr_model:
        vision = VisionClient(config.api_endpoint, config.api_key, config.ocr_model)

    def run(path: Path, account_type: str) -> ExtractionResult:
        return extract_document(path, account_type, vision)

    return run


def extract_document(path: Path, account_type: str, vision: VisionClient | None) -> ExtractionResult:
    result = ExtractionResult()
    texts = []
    with pdfplumber.open(path) as pdf:
        for index, page in enumerate(pdf.pages):
            full = page.extract_text() or ""
            rows = page.crop((0, 0, page.width * TRANSACTION_COLUMN_RATIO, page.height))
            texts.append((index + 1, full, rows.extract_text() or ""))

    card_groups: list[list[credit_text.CardPage]] = []
    scanned: list[int] = []
    for page_no, text, rows in texts:
        if not text.strip():
            scanned.append(page_no)
        elif credit_text.is_card_statement_page(text):
            result.pages.append(PageRecord(page_no, "text", "statement", text))
            if credit_text.starts_card_statement(text) or not card_groups:
                card_groups.append([])
            card_groups[-1].append(credit_text.CardPage(page_no, text, rows))
        else:
            result.pages.append(PageRecord(page_no, "text", "other", text))

    for group in card_groups:
        result.statements.append(credit_text.build_card_statement(group))

    if scanned:
        if vision is None:
            raise ExtractionError(
                f"Pages {', '.join(map(str, scanned))} have no text. "
                "Scanned pages need OCR, which is not configured."
            )
        images = render_pages(path)
        reads = []
        for page_no in scanned:
            data = vision.read_page(images[page_no - 1])
            reads.append((page_no, data))
            result.pages.append(
                PageRecord(
                    page_no,
                    "vision",
                    str(data.get("page_type", "other")),
                    json.dumps(data),
                    vision.last_tokens,
                )
            )
        result.statements.extend(_build_vision_statements(reads, account_type))
        web_pages = [page_no for page_no, data in reads if data.get("page_type") == "web_page"]
        if web_pages:
            result.statements.append(_build_web_transactions(reads))

    result.statements = apply_overlap_rules(result.statements)
    return result


def apply_overlap_rules(statements: list[ParsedStatement]) -> list[ParsedStatement]:
    """Discard statements whose period overlaps an earlier one, and online-banking
    transactions that fall inside any accepted statement period."""
    accepted: list[tuple[date, date]] = []
    result: list[ParsedStatement] = []
    for statement in statements:
        if statement.source == "web":
            continue
        if statement.period_start is None:
            result.append(statement)
            continue
        overlap = [
            (start, end)
            for start, end in accepted
            if statement.period_start < end and start < statement.period_end
        ]
        if overlap:
            start, end = overlap[0]
            statement.discarded_reason = (
                f"Overlaps a statement for {start.isoformat()} to {end.isoformat()}"
            )
        else:
            accepted.append((statement.period_start, statement.period_end))
        result.append(statement)

    for statement in statements:
        if statement.source != "web":
            continue
        statement.transactions = [
            txn
            for txn in statement.transactions
            if not any(start <= txn.txn_date <= end for start, end in accepted)
        ]
        result.append(statement)
    return result


def _build_web_transactions(reads: list[tuple[int, dict[str, Any]]]) -> ParsedStatement:
    # Online-banking pages carry their own year in each date, so no period is needed.
    web = ParsedStatement(source="web")
    for page_no, data in reads:
        if data.get("page_type") != "web_page":
            continue
        web.pages.append(page_no)
        for row in data.get("transactions") or []:
            txn = _vision_transaction(row, page_no)
            if txn is None:
                continue
            month, day, year = parse_month_day(txn.printed_date)
            if year is None:
                continue
            txn.txn_date = date(year, month, day)
            web.transactions.append(txn)
    return web


def _build_vision_statements(
    reads: list[tuple[int, dict[str, Any]]], account_type: str
) -> list[ParsedStatement]:
    statements: list[ParsedStatement] = []
    current: ParsedStatement | None = None

    for page_no, data in reads:
        if data.get("page_type") != "statement":
            continue
        if current is None or data.get("period_start"):
            current = ParsedStatement(source="vision")
            statements.append(current)
            if data.get("period_start") and data.get("period_end"):
                current.period_start, current.period_end = parse_period(
                    str(data["period_start"]), str(data["period_end"])
                )
        current.pages.append(page_no)
        _fill_summary(current, data)
        for row in data.get("transactions") or []:
            txn = _vision_transaction(row, page_no)
            if txn is not None:
                current.transactions.append(txn)

    for statement in statements:
        _resolve_dates(statement, account_type)
    return statements


def _fill_summary(statement: ParsedStatement, data: dict[str, Any]) -> None:
    if statement.opening_cents is None:
        statement.opening_cents = _cents(data.get("opening_balance"))
    if statement.closing_cents is None:
        statement.closing_cents = _cents(data.get("closing_balance"))
    if statement.debit_count is None:
        statement.debit_count = _int(data.get("debit_count"))
    if statement.debit_total_cents is None:
        statement.debit_total_cents = _cents(data.get("debit_total"))
    if statement.credit_count is None:
        statement.credit_count = _int(data.get("credit_count"))
    if statement.credit_total_cents is None:
        statement.credit_total_cents = _cents(data.get("credit_total"))


def _vision_transaction(row: dict[str, Any], page_no: int) -> ParsedTransaction | None:
    debit = _cents(row.get("debit"))
    credit = _cents(row.get("credit"))
    if (debit is None) == (credit is None):
        return None
    direction, amount = ("debit", debit) if debit is not None else ("credit", credit)
    return ParsedTransaction(
        printed_date=str(row.get("date") or ""),
        description=str(row.get("description") or "").strip(),
        direction=direction,
        amount_cents=amount,
        balance_cents=_cents(row.get("balance")),
        cheque_no=str(row.get("cheque_no") or ""),
        page_no=page_no,
    )


def _resolve_dates(statement: ParsedStatement, account_type: str) -> None:
    if statement.period_start is None or statement.period_end is None:
        raise ExtractionError("A statement period could not be read from the document")
    for txn in statement.transactions:
        month, day, _year = parse_month_day(txn.printed_date)
        txn.txn_date = resolve_date(month, day, statement.period_start, statement.period_end)


def _cents(value: Any) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    try:
        return parse_money_cents(str(value).replace(",", ""))
    except ExtractionError:
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None
