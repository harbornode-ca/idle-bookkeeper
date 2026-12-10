import json

import httpx
import pytest

from ibk.services.extraction.parsing import ExtractionError
from ibk.services.extraction.pipeline import _build_vision_statements
from ibk.services.extraction.reconcile import describe, is_reconciled, reconcile
from ibk.services.extraction.vision import VisionClient


def completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def client_with(responses):
    calls = []
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    transport = httpx.MockTransport(handler)
    return VisionClient("https://ocr.test/v1", "sk-test", "vision-model", transport), calls


def test_read_page_sends_image_and_parses_json():
    client, calls = client_with([completion(json.dumps({"page_type": "cheque"}))])

    data = client.read_page(b"\x89PNG fake")

    assert data == {"page_type": "cheque"}
    request = calls[0]
    assert request.url == "https://ocr.test/v1/chat/completions"
    assert request.headers["Authorization"] == "Bearer sk-test"
    body = json.loads(request.content)
    assert body["model"] == "vision-model"
    assert body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_invalid_json_is_retried_once():
    client, calls = client_with(
        [completion("not json"), completion('```json\n{"page_type": "statement"}\n```')]
    )

    assert client.read_page(b"png") == {"page_type": "statement"}
    assert len(calls) == 2


def test_repeated_invalid_json_is_an_error():
    client, _ = client_with([completion("nope"), completion("still nope")])

    with pytest.raises(ExtractionError, match="invalid JSON"):
        client.read_page(b"png")


def test_http_failure_is_an_error():
    client, _ = client_with([httpx.Response(500, json={"error": "down"})])

    with pytest.raises(ExtractionError, match="OCR request failed"):
        client.read_page(b"png")


def statement_page(period_start, period_end, opening, closing, debit_total, rows):
    return {
        "page_type": "statement",
        "period_start": period_start,
        "period_end": period_end,
        "opening_balance": opening,
        "closing_balance": closing,
        "debit_count": len(rows),
        "debit_total": debit_total,
        "credit_count": 0,
        "credit_total": "0.00",
        "transactions": [
            {"date": date, "description": text, "cheque_no": "", "debit": amount,
             "credit": None, "balance": None}
            for date, text, amount in rows
        ],
    }


def td_august_page():
    return statement_page(
        "AUG 29/25",
        "SEP 29/25",
        "3,809.15",
        "2,389.04",
        "1,420.11",
        [
            ("SEP03", "ROGERS11PMT# R9L3Z9", "78.59"),
            ("SEP05", "RGRS 9 DIGIT ZL#023", "14.49"),
            ("SEP05", "RGRS 9 DIGIT RX#045", "15.81"),
            ("SEP17", "ENERCARE HS Z3Q5H9", "31.69"),
            ("SEP23", "WH532 TFR-TO C/C", "13.54"),
            ("SEP29", "FORD CREDIT CA APY", "1,243.99"),
            ("SEP29", "MONTHLY PLAN FEE", "19.00"),
            ("SEP29", "PAPER STMT FEE", "3.00"),
        ],
    )


def test_scanned_statement_pages_group_and_reconcile():
    reads = [
        (1, td_august_page()),
        (2, {"page_type": "cheque", "transactions": []}),
        (3, {"page_type": "web_page", "transactions": [
            {"date": "NOV06", "description": "not a statement", "debit": "9.99"}
        ]}),
    ]

    statements = _build_vision_statements(reads, "Bank")

    assert len(statements) == 1
    statement = statements[0]
    assert statement.pages == [1]
    assert len(statement.transactions) == 8
    assert statement.transactions[0].txn_date.isoformat() == "2025-09-03"
    assert statement.transactions[0].printed_date == "SEP03"
    checks = reconcile(statement, "Bank")
    assert is_reconciled(checks), describe(checks)


def test_each_statement_period_starts_a_new_statement():
    second = statement_page("JUL 31/25", "AUG 29/25", "5,609.64", "3,809.15", "11,800.49", [])
    reads = [(1, td_august_page()), (2, second)]

    statements = _build_vision_statements(reads, "Bank")

    assert [s.pages for s in statements] == [[1], [2]]
    assert statements[1].period_start.isoformat() == "2025-07-31"


def test_row_with_both_amounts_is_skipped_not_guessed():
    page = td_august_page()
    page["transactions"].append(
        {"date": "SEP29", "description": "unclear", "debit": "5.00", "credit": "5.00"}
    )

    statements = _build_vision_statements([(1, page)], "Bank")

    assert len(statements[0].transactions) == 8


def test_tokens_from_the_response_are_recorded():
    body = {
        "choices": [{"message": {"content": json.dumps({"page_type": "cheque"})}}],
        "usage": {"prompt_tokens": 900, "completion_tokens": 300, "total_tokens": 1200},
    }
    client, _ = client_with([httpx.Response(200, json=body)])

    client.read_page(b"png")

    assert client.last_tokens == 1200


def test_locate_cheques_returns_boxes():
    body = {"cheques": [{"x_min": 10, "y_min": 20, "x_max": 400, "y_max": 300}]}
    client, calls = client_with([completion(json.dumps(body))])

    boxes = client.locate_cheques(b"png")

    assert boxes == body["cheques"]
    sent = json.loads(calls[0].content)["messages"][0]["content"][0]["text"]
    assert "Locate each cheque" in sent


def test_read_cheque_returns_fields():
    body = {"payee": "Joe", "amount_numerals": "12.00", "confidence": "high"}
    client, calls = client_with([completion(json.dumps(body))])

    assert client.read_cheque(b"png") == body
    sent = json.loads(calls[0].content)["messages"][0]["content"][0]["text"]
    assert "cheque image" in sent


def test_empty_content_is_an_error_not_a_crash():
    body = {"choices": [{"message": {"content": None}}]}
    client, _ = client_with([httpx.Response(200, json=body), httpx.Response(200, json=body)])

    with pytest.raises(ExtractionError, match="invalid JSON"):
        client.read_page(b"png")


def test_read_cheques_page_returns_list():
    body = {"cheques": [{"payee": "Joe", "amount_numerals": "12.00"}]}
    client, calls = client_with([completion(json.dumps(body))])

    assert client.read_cheques_page(b"png") == body["cheques"]
    sent = json.loads(calls[0].content)["messages"][0]["content"][0]["text"]
    assert "several cheques" in sent


def test_web_transaction_without_year_resolves_from_periods():
    from datetime import date

    from ibk.services.extraction.pipeline import _build_web_transactions

    reads = [
        (25, {
            "page_type": "web_page",
            "transactions": [
                {"date": "Oct 02", "description": "online purchase", "debit": "10.00", "credit": None},
                {"date": "02/10", "description": "ambiguous", "debit": "5.00", "credit": None},
                {"date": "2024-01-15", "description": "printed year", "debit": "7.00", "credit": None},
            ],
        })
    ]

    web = _build_web_transactions(reads, [date(2025, 8, 29), date(2025, 9, 29)])

    assert [str(t.txn_date) for t in web.transactions] == ["2025-10-02", "2025-10-02", "2024-01-15"]
    assert web.transactions[0].low_confidence is False
    assert web.transactions[1].low_confidence is True


def test_vision_transaction_printed_year_is_used():
    page = statement_page("AUG 29/25", "SEP 29/25", "0.00", "0.00", "0.00", [])
    page["transactions"] = [
        {"date": "SEP05/24", "description": "old", "cheque_no": "", "debit": "1.00",
         "credit": None, "balance": None}
    ]

    statements = _build_vision_statements([(1, page)], "Bank")

    assert statements[0].transactions[0].txn_date.isoformat() == "2024-09-05"
