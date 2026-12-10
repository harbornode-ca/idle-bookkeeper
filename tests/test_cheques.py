from datetime import date

import pytest
from PIL import Image

from ibk.services.extraction.models import ParsedStatement, ParsedTransaction
from ibk.services.extraction.parsing import parse_amount_words, parse_written_date
from ibk.services.extraction.pipeline import dedupe_cheques, extract_document


@pytest.mark.parametrize(
    ("text", "cents"),
    [
        ("Thirty nine hundred seventy seven and 60/100 DOLLARS", 397760),
        ("One thousand two hundred forty-three and 99/100", 124399),
        ("Six thousand one hundred four and 28/100 dollars", 610428),
        ("Three hundred dollars", 30000),
        ("Nineteen dollars and sixty cents", 1960),
        ("One million five", 100000500),
    ],
)
def test_amount_in_words(text, cents):
    assert parse_amount_words(text) == cents


@pytest.mark.parametrize("text", ["", "a lot of money", "one thousand blargh"])
def test_unreadable_amount_words(text):
    assert parse_amount_words(text) is None


def test_written_dates():
    assert parse_written_date("24/03/2025", "auto") == (date(2025, 3, 24), False)
    assert parse_written_date("2025-03-24", "auto") == (date(2025, 3, 24), False)
    assert parse_written_date("March 24, 2025", "auto") == (date(2025, 3, 24), False)
    assert parse_written_date("24 March 2025", "auto") == (date(2025, 3, 24), False)


def test_ambiguous_numeric_date_uses_account_format():
    assert parse_written_date("03/04/2025", "auto") == (date(2025, 4, 3), True)
    assert parse_written_date("03/04/2025", "MM/DD") == (date(2025, 3, 4), False)
    assert parse_written_date("03/04/2025", "DD/MM") == (date(2025, 4, 3), False)


def test_yearless_date_takes_year_from_statement_period():
    periods = [date(2024, 10, 31), date(2024, 12, 31), date(2025, 8, 29), date(2025, 9, 29)]

    assert parse_written_date("Sep 05", "auto", periods) == (date(2025, 9, 5), False)
    assert parse_written_date("Dec 31", "auto", periods) == (date(2024, 12, 31), False)


class FakeVision:
    """Stands in for the vision client: one page, two cheques side by side."""

    def __init__(self):
        self.last_tokens = 0
        self.data = [
                {
                    "payee": "E.M.E Engineering Inc",
                    "date": "24/03/2025",
                    "amount_numerals": "3977.60",
                    "amount_words": "Thirty nine hundred seventy seven and 60/100 DOLLARS",
                    "cheque_no": "0019",
                    "memo": "INV 1062",
                    "confidence": "high",
                    "uncertain_fields": [],
                },
                {
                    "payee": "Landlord Co",
                    "date": "04/03/2025",
                    "amount_numerals": "1500.00",
                    "amount_words": "One thousand four hundred and 00/100",
                    "cheque_no": "0020",
                    "memo": "",
                    "confidence": "low",
                    "uncertain_fields": ["payee"],
                },
        ]
        self._index = 0

    def read_page(self, png):
        self.last_tokens = 500
        return {"page_type": "cheque"}

    def locate_cheques(self, png):
        self.last_tokens = 300
        return [
            {"x_min": 0, "y_min": 0, "x_max": 480, "y_max": 1000},
            {"x_min": 520, "y_min": 0, "x_max": 1000, "y_max": 1000},
        ]

    def read_cheques_page(self, png):
        self.last_tokens = 600
        return list(self.data)

    def read_cheque(self, png):
        self.last_tokens = 700
        cheque = self.data[self._index]
        self._index += 1
        return cheque


@pytest.fixture
def cheque_image(tmp_path):
    path = tmp_path / "cheques.png"
    Image.new("RGB", (1000, 600), "white").save(path)
    return path


def test_image_upload_with_several_cheques_on_one_page(cheque_image):
    result = extract_document(cheque_image, "Bank", FakeVision(), "auto")

    assert len(result.statements) == 1
    cheques = result.statements[0]
    assert cheques.source == "cheque"
    assert cheques.pages == [1]
    assert len(cheques.transactions) == 2

    first, second = cheques.transactions
    assert first.payee == "E.M.E Engineering Inc"
    assert first.description == "E.M.E Engineering Inc"
    assert first.amount_cents == 397760
    assert first.cheque_no == "0019"
    assert first.memo == "INV 1062"
    assert first.txn_date == date(2025, 3, 24)
    assert first.low_confidence is False
    assert first.direction == "debit"

    assert second.amount_cents == 150000
    assert second.txn_date == date(2025, 3, 4)
    assert second.low_confidence is True
    assert "amount differs" in second.confidence_notes
    assert "uncertain" in second.confidence_notes

    # classify + whole-page read
    assert result.pages[0].tokens == 500 + 600


def test_image_without_ocr_configuration_is_an_error(cheque_image):
    from ibk.services.extraction.parsing import ExtractionError

    with pytest.raises(ExtractionError, match="OCR, which is not configured"):
        extract_document(cheque_image, "Bank", None)


def listed_txn(amount, cheque_no="", description="payment", day=date(2025, 3, 24)):
    return ParsedTransaction(
        printed_date="Mar 24",
        description=description,
        direction="debit",
        amount_cents=amount,
        cheque_no=cheque_no,
        txn_date=day,
    )


def cheque_txn(amount, cheque_no="0019"):
    return ParsedTransaction(
        printed_date="24/03/2025",
        description="E.M.E Engineering Inc",
        direction="debit",
        amount_cents=amount,
        cheque_no=cheque_no,
        txn_date=date(2025, 3, 24),
    )


def test_cheque_matching_a_statement_debit_is_removed():
    statement = ParsedStatement(
        source="vision",
        period_start=date(2025, 2, 28),
        period_end=date(2025, 3, 31),
        transactions=[listed_txn(397760, cheque_no="19")],
    )
    cheques = ParsedStatement(
        source="cheque", transactions=[cheque_txn(397760), cheque_txn(50000, "0021")]
    )

    dedupe_cheques([statement, cheques])

    assert [t.cheque_no for t in cheques.transactions] == ["0021"]
    assert "duplicate" in cheques.note
    assert cheques.discarded_reason == ""


def test_all_duplicate_cheques_discard_the_cheque_statement():
    statement = ParsedStatement(
        source="vision", transactions=[listed_txn(397760, description="CHQ 0019 payment")]
    )
    cheques = ParsedStatement(source="cheque", transactions=[cheque_txn(397760)])

    dedupe_cheques([statement, cheques])

    assert "already listed" in cheques.discarded_reason


def test_distinct_cheque_is_kept():
    statement = ParsedStatement(source="vision", transactions=[listed_txn(397760, "19")])
    cheques = ParsedStatement(source="cheque", transactions=[cheque_txn(397761)])

    dedupe_cheques([statement, cheques])

    assert len(cheques.transactions) == 1
    assert cheques.discarded_reason == ""


def test_compact_eight_digit_dates():
    assert parse_written_date("30072025", "auto") == (date(2025, 7, 30), False)
    assert parse_written_date("20250806", "auto") == (date(2025, 8, 6), False)


def test_crop_is_padded_and_upscaled():
    from io import BytesIO

    from ibk.services.extraction.pipeline import _crop_cheque

    buffer = BytesIO()
    Image.new("RGB", (1000, 600), "white").save(buffer, format="PNG")

    crop = _crop_cheque(buffer.getvalue(), {"x_min": 100, "y_min": 100, "x_max": 400, "y_max": 300})

    assert Image.open(BytesIO(crop)).width >= 1000


class FlakyVision(FakeVision):
    """Whole-page read finds nothing; first crop read returns no amount,
    and the enlarged retry succeeds."""

    def __init__(self):
        super().__init__()
        self.calls = 0

    def read_cheques_page(self, png):
        self.last_tokens = 100
        return []

    def locate_cheques(self, png):
        self.last_tokens = 100
        return [{"x_min": 0, "y_min": 0, "x_max": 1000, "y_max": 1000}]

    def read_cheque(self, png):
        self.last_tokens = 100
        self.calls += 1
        if self.calls == 1:
            return {"payee": None, "amount_numerals": None, "amount_words": None}
        return {
            "payee": "Retry Co",
            "date": "2025-01-15",
            "amount_numerals": "42.50",
            "amount_words": "Forty two and 50/100",
            "cheque_no": "0007",
            "memo": "",
            "confidence": "high",
            "uncertain_fields": [],
        }


def test_unreadable_cheque_is_retried_enlarged(cheque_image):
    result = extract_document(cheque_image, "Bank", FlakyVision(), "auto")

    cheques = result.statements[0]
    assert [t.payee for t in cheques.transactions] == ["Retry Co"]
    assert cheques.transactions[0].amount_cents == 4250
    assert cheques.note == ""


class FrontAndBackVision(FakeVision):
    """Left box is a cheque front, right box is its back."""

    def __init__(self):
        super().__init__()
        self.data = [
                {
                    "payee": "Simco Block",
                    "date": "24/07/2025",
                    "amount_numerals": "34.56",
                    "amount_words": "Thirty four and 56/100",
                    "cheque_no": "0020",
                    "memo": "",
                    "confidence": "high",
                    "uncertain_fields": [],
                    "side": "front",
                },
                {
                    "payee": None,
                    "date": "2025-08-05",
                    "amount_numerals": None,
                    "amount_words": None,
                    "cheque_no": "0020",
                    "memo": "",
                    "confidence": "high",
                    "uncertain_fields": [],
                    "side": "back",
                },
        ]
        self._index = 0


def test_cheque_back_is_skipped_without_counting_as_failure(cheque_image):
    result = extract_document(cheque_image, "Bank", FrontAndBackVision(), "auto")

    cheques = result.statements[0]
    assert [t.cheque_no for t in cheques.transactions] == ["0020"]
    assert cheques.note == ""
