from datetime import date
from pathlib import Path

from ibk.services.extraction.models import ExtractionResult, ParsedStatement


def stub_extractor(path: Path, account_type: str, date_input_format: str = "auto") -> ExtractionResult:
    """Stands in for real extraction where a test only checks job and status handling."""
    statement = ParsedStatement(
        source="text",
        period_start=date(2025, 8, 29),
        period_end=date(2025, 9, 29),
        opening_cents=10000,
        closing_cents=10000,
        debit_count=0,
        debit_total_cents=0,
        credit_count=0,
        credit_total_cents=0,
    )
    return ExtractionResult(statements=[statement])
