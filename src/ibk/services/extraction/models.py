from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date


@dataclass
class ParsedTransaction:
    printed_date: str
    description: str
    direction: str
    amount_cents: int
    balance_cents: int | None = None
    cheque_no: str = ""
    reference: str = ""
    page_no: int = 0
    txn_date: date | None = None
    payee: str = ""
    memo: str = ""
    low_confidence: bool = False
    confidence_notes: str = ""


@dataclass
class ParsedStatement:
    source: str
    pages: list[int] = field(default_factory=list)
    period_start: date | None = None
    period_end: date | None = None
    opening_cents: int | None = None
    closing_cents: int | None = None
    debit_count: int | None = None
    debit_total_cents: int | None = None
    credit_count: int | None = None
    credit_total_cents: int | None = None
    transactions: list[ParsedTransaction] = field(default_factory=list)
    discarded_reason: str = ""
    note: str = ""


@dataclass(frozen=True)
class PageRecord:
    page_no: int
    source: str
    page_type: str
    raw: str
    tokens: int = 0


@dataclass
class ExtractionResult:
    statements: list[ParsedStatement] = field(default_factory=list)
    pages: list[PageRecord] = field(default_factory=list)
