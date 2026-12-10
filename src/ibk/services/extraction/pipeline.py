from __future__ import annotations

import io
import json
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pdfplumber
from PIL import Image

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
    parse_amount_words,
    parse_money_cents,
    parse_month_day,
    parse_period,
    parse_written_date,
    resolve_date,
)
from ibk.services.extraction.vision import VisionClient, render_pages

Extractor = Callable[[Path, str, str], ExtractionResult]

# Transaction rows sit left of the summary panel on card statements.
TRANSACTION_COLUMN_RATIO = 0.625

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}


def make_extractor(config: Config) -> Extractor:
    vision = None
    if config.api_key and config.ocr_model:
        vision = VisionClient(config.api_endpoint, config.api_key, config.ocr_model)

    def run(path: Path, account_type: str, date_input_format: str = "auto") -> ExtractionResult:
        return extract_document(path, account_type, vision, date_input_format)

    return run


def extract_document(
    path: Path,
    account_type: str,
    vision: VisionClient | None,
    date_input_format: str = "auto",
) -> ExtractionResult:
    result = ExtractionResult()
    is_image = path.suffix.lower() in IMAGE_SUFFIXES
    scanned: list[int] = []
    images_by_page: dict[int, bytes] = {}

    if is_image:
        scanned = [1]
        images_by_page = {1: path.read_bytes()}
    else:
        card_groups: list[list[credit_text.CardPage]] = []
        with pdfplumber.open(path) as pdf:
            for index, page in enumerate(pdf.pages):
                page_no = index + 1
                full = page.extract_text() or ""
                if not full.strip():
                    scanned.append(page_no)
                    continue
                if credit_text.is_card_statement_page(full):
                    rows = page.crop((0, 0, page.width * TRANSACTION_COLUMN_RATIO, page.height))
                    result.pages.append(PageRecord(page_no, "text", "statement", full))
                    if credit_text.starts_card_statement(full) or not card_groups:
                        card_groups.append([])
                    card_groups[-1].append(
                        credit_text.CardPage(page_no, full, rows.extract_text() or "")
                    )
                else:
                    result.pages.append(PageRecord(page_no, "text", "other", full))
        for group in card_groups:
            result.statements.append(credit_text.build_card_statement(group))

    if scanned:
        if vision is None:
            if is_image:
                raise ExtractionError("This image needs OCR, which is not configured.")
            raise ExtractionError(
                f"Pages {', '.join(map(str, scanned))} have no text. "
                "Scanned pages need OCR, which is not configured."
            )
        if not is_image:
            rendered = render_pages(path)
            images_by_page = {page_no: rendered[page_no - 1] for page_no in scanned}

        reads: list[tuple[int, dict[str, Any]]] = []
        tokens_by_page: dict[int, int] = {}
        for page_no in scanned:
            data = vision.read_page(images_by_page[page_no])
            tokens_by_page[page_no] = tokens_by_page.get(page_no, 0) + vision.last_tokens
            reads.append((page_no, data))

        result.statements.extend(_build_vision_statements(reads, account_type))

        periods = [
            boundary
            for statement in result.statements
            for boundary in (statement.period_start, statement.period_end)
            if boundary is not None
        ]

        web_pages = [page_no for page_no, data in reads if data.get("page_type") == "web_page"]
        if web_pages:
            result.statements.append(_build_web_transactions(reads, periods))
        cheque = _build_cheque_statement(
            reads, images_by_page, vision, date_input_format, periods, tokens_by_page
        )
        if cheque is not None:
            result.statements.append(cheque)

        for page_no, data in reads:
            result.pages.append(
                PageRecord(
                    page_no,
                    "vision",
                    str(data.get("page_type", "other")),
                    json.dumps(data),
                    tokens_by_page.get(page_no, 0),
                )
            )

    result.statements = apply_overlap_rules(result.statements)
    dedupe_cheques(result.statements)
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


def dedupe_cheques(statements: list[ParsedStatement]) -> None:
    """Drop cheques already listed as statement transactions in the same file."""
    listed = [
        txn
        for statement in statements
        if statement.source not in ("cheque", "web")
        and not statement.discarded_reason
        for txn in statement.transactions
    ]
    if not listed:
        return
    for statement in statements:
        if statement.source != "cheque" or statement.discarded_reason:
            continue
        kept = [txn for txn in statement.transactions if not _duplicates_statement(txn, listed)]
        removed = len(statement.transactions) - len(kept)
        if not removed:
            continue
        message = f"{removed} cheque(s) duplicate statement transactions"
        statement.note = f"{statement.note}; {message}" if statement.note else message
        statement.transactions = kept
        if not kept:
            statement.discarded_reason = "All cheques are already listed on the statement pages"


def _norm_cheque_no(value: str) -> str:
    return re.sub(r"\D", "", value or "").lstrip("0")


def _duplicates_statement(txn: ParsedTransaction, listed: list[ParsedTransaction]) -> bool:
    number = _norm_cheque_no(txn.cheque_no)
    for other in listed:
        if other.amount_cents != txn.amount_cents:
            continue
        if number and _norm_cheque_no(other.cheque_no) == number:
            return True
        if number and re.search(rf"(?<!\d)0*{re.escape(number)}(?!\d)", other.description or ""):
            return True
        if (
            not number
            and not _norm_cheque_no(other.cheque_no)
            and other.txn_date is not None
            and other.txn_date == txn.txn_date
        ):
            return True
    return False


def _build_cheque_statement(
    reads: list[tuple[int, dict[str, Any]]],
    images_by_page: dict[int, bytes],
    vision: VisionClient,
    date_input_format: str,
    periods: list[date],
    tokens_by_page: dict[int, int],
) -> ParsedStatement | None:
    cheque_pages = [page_no for page_no, data in reads if data.get("page_type") == "cheque"]
    if not cheque_pages:
        return None

    statement = ParsedStatement(source="cheque", pages=cheque_pages)
    failures = 0
    seen_numbers: set[str] = set()
    for page_no in cheque_pages:
        png = images_by_page[page_no]
        page_txns, page_failures = _cheques_from_page(
            png, vision, page_no, date_input_format, periods, tokens_by_page, seen_numbers
        )
        statement.transactions.extend(page_txns)
        failures += page_failures

    if failures:
        statement.note = f"{failures} cheque(s) could not be read"
    return statement


def _cheques_from_page(
    png: bytes,
    vision: VisionClient,
    page_no: int,
    date_input_format: str,
    periods: list[date],
    tokens_by_page: dict[int, int],
    seen_numbers: set[str],
) -> tuple[list[ParsedTransaction], int]:
    # Whole-page reading keeps each cheque's printed caption in context.
    try:
        rows = vision.read_cheques_page(png)
    except ExtractionError:
        rows = []
    tokens_by_page[page_no] = tokens_by_page.get(page_no, 0) + vision.last_tokens

    txns: list[ParsedTransaction] = []
    failures = 0
    for row in rows:
        if str(row.get("side") or "").strip().lower() == "back":
            continue
        txn = _cheque_transaction(row, page_no, date_input_format, periods)
        if txn is None:
            failures += 1
            continue
        if _keep_txn(txn, seen_numbers):
            txns.append(txn)

    if txns:
        return txns, failures

    # Fallback: locate each cheque and read crops one by one.
    try:
        boxes = vision.locate_cheques(png)
    except ExtractionError:
        boxes = []
    tokens_by_page[page_no] = tokens_by_page.get(page_no, 0) + vision.last_tokens

    crops = [crop for box in boxes if (crop := _crop_cheque(png, box)) is not None]
    if not crops:
        crops = [png]

    failures = 0
    for crop in crops:
        txn, is_back = _read_one_cheque(
            crop, vision, page_no, date_input_format, periods, tokens_by_page
        )
        if is_back:
            continue
        if txn is None:
            txn, is_back = _read_one_cheque(
                _upscale(crop), vision, page_no, date_input_format, periods, tokens_by_page
            )
            if is_back:
                continue
        if txn is None:
            failures += 1
            continue
        if _keep_txn(txn, seen_numbers):
            txns.append(txn)
    return txns, failures


def _keep_txn(txn: ParsedTransaction, seen_numbers: set[str]) -> bool:
    number = _norm_cheque_no(txn.cheque_no)
    if number and number in seen_numbers:
        return False
    if number:
        seen_numbers.add(number)
    return True


def _read_one_cheque(
    crop: bytes,
    vision: VisionClient,
    page_no: int,
    date_input_format: str,
    periods: list[date],
    tokens_by_page: dict[int, int],
) -> tuple[ParsedTransaction | None, bool]:
    try:
        data = vision.read_cheque(crop)
    except ExtractionError:
        return None, False
    tokens_by_page[page_no] = tokens_by_page.get(page_no, 0) + vision.last_tokens
    if str(data.get("side") or "").strip().lower() == "back":
        return None, True
    return _cheque_transaction(data, page_no, date_input_format, periods), False


def _upscale(png: bytes) -> bytes:
    try:
        image = Image.open(io.BytesIO(png))
        enlarged = image.resize((image.width * 2, image.height * 2), Image.LANCZOS)
        buffer = io.BytesIO()
        enlarged.save(buffer, format="PNG")
        return buffer.getvalue()
    except OSError:
        return png


def _crop_cheque(png: bytes, box: dict[str, Any]) -> bytes | None:
    try:
        image = Image.open(io.BytesIO(png))
        width, height = image.size
        x_min = max(0, min(1000, int(box["x_min"])))
        y_min = max(0, min(1000, int(box["y_min"])))
        x_max = max(0, min(1000, int(box["x_max"])))
        y_max = max(0, min(1000, int(box["y_max"])))
        if x_max <= x_min or y_max <= y_min:
            return None
        pad_x = (x_max - x_min) * 4 // 100
        pad_y = (y_max - y_min) * 8 // 100
        crop = image.crop(
            (
                max(0, x_min - pad_x) * width // 1000,
                max(0, y_min - pad_y) * height // 1000,
                min(1000, x_max + pad_x) * width // 1000,
                min(1000, y_max + pad_y) * height // 1000,
            )
        )
        if crop.width and crop.width < 1000:
            factor = -(-1000 // crop.width)
            crop = crop.resize((crop.width * factor, crop.height * factor), Image.LANCZOS)
        buffer = io.BytesIO()
        crop.save(buffer, format="PNG")
        return buffer.getvalue()
    except (KeyError, TypeError, ValueError, OSError):
        return None


def _cheque_transaction(
    data: dict[str, Any],
    page_no: int,
    date_input_format: str,
    periods: list[date],
) -> ParsedTransaction | None:
    notes: list[str] = []
    low = False

    numerals = _cents(data.get("amount_numerals"))
    words = parse_amount_words(str(data.get("amount_words") or ""))
    if numerals is not None:
        amount = numerals
        if words is not None and words != numerals:
            low = True
            notes.append(f"amount differs between numerals ({numerals}) and words ({words})")
    elif words is not None:
        amount = words
        low = True
        notes.append("amount read from words only")
    else:
        return None

    payee = str(data.get("payee") or "").strip()
    if not payee:
        low = True
        notes.append("payee unreadable")

    printed_date = str(data.get("date") or "")
    txn_date, ambiguous = parse_written_date(printed_date, date_input_format, periods)
    if txn_date is None:
        low = True
        notes.append("date unreadable")
        txn_date = periods[-1] if periods else date.today()
    elif ambiguous:
        low = True
        notes.append("date ambiguous, day/month order assumed")

    if str(data.get("confidence") or "").strip().lower() == "low":
        low = True
        notes.append("low confidence reading")
    uncertain = data.get("uncertain_fields")
    if isinstance(uncertain, list) and uncertain:
        low = True
        notes.append("uncertain: " + ", ".join(str(field) for field in uncertain))

    cheque_no = str(data.get("cheque_no") or "").strip()
    memo = str(data.get("memo") or "").strip()
    description = payee or memo or (f"Cheque {cheque_no}".strip() or "Cheque")

    return ParsedTransaction(
        printed_date=printed_date,
        description=description,
        direction="debit",
        amount_cents=amount,
        cheque_no=cheque_no,
        page_no=page_no,
        txn_date=txn_date,
        payee=payee,
        memo=memo,
        low_confidence=low,
        confidence_notes="; ".join(notes),
    )


def _build_web_transactions(
    reads: list[tuple[int, dict[str, Any]]], periods: list[date] | None = None
) -> ParsedStatement:
    # Dates must always carry a year: use the printed year when present,
    # otherwise resolve it from the statement periods in the same file.
    web = ParsedStatement(source="web")
    for page_no, data in reads:
        if data.get("page_type") != "web_page":
            continue
        web.pages.append(page_no)
        for row in data.get("transactions") or []:
            txn = _vision_transaction(row, page_no)
            if txn is None:
                continue
            txn_date, ambiguous = parse_written_date(txn.printed_date, "auto", periods or [])
            if txn_date is None:
                txn.txn_date = date.today()
                txn.low_confidence = True
                txn.confidence_notes = "date year assumed from import date; verify"
            else:
                txn.txn_date = txn_date
                if ambiguous:
                    txn.low_confidence = True
                    txn.confidence_notes = "date ambiguous, day/month order assumed; verify"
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
        month, day, year = parse_month_day(txn.printed_date)
        if year is not None:
            try:
                txn.txn_date = date(year, month, day)
                continue
            except ValueError:
                pass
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
