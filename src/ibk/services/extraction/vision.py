from __future__ import annotations

import base64
import io
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pypdfium2 as pdfium

from ibk.services.extraction.parsing import ExtractionError

RENDER_SCALE = 2.0
MAX_ATTEMPTS = 2

logger = logging.getLogger(__name__)

PAGE_PROMPT = """You are reading one page of a Canadian bank or credit card document.
Return only a JSON object with this shape:
{
  "page_type": "statement" | "cheque" | "web_page" | "other",
  "period_start": "date as printed, e.g. AUG 29/25, or null",
  "period_end": "date as printed, or null",
  "opening_balance": "amount, or null",
  "closing_balance": "amount, or null",
  "debit_count": integer or null,
  "debit_total": "amount, or null",
  "credit_count": integer or null,
  "credit_total": "amount, or null",
  "transactions": [
    {
      "date": "date as printed in the date column, e.g. SEP05",
      "description": "text as printed",
      "cheque_no": "cheque number or empty string",
      "debit": "amount in the cheque/debit or withdrawals column, or null",
      "credit": "amount in the deposit/credit or deposits column, or null",
      "balance": "running balance after this row, or null"
    }
  ]
}
Rules:
- "statement" is a page that lists account transactions. "cheque" is an image of a cheque.
  "web_page" is a screenshot of online banking. Use "other" for anything else.
- Amounts are plain numbers as printed, for example 1,243.99. Do not include currency symbols.
- Put each amount in the column it is printed under. Never put one amount in both columns.
- On online banking pages, the Withdrawals column is "debit" and the Deposits column is "credit".
- For online banking pages, include the year in each date, as printed.
- Skip the balance forward row. Include only transactions printed on this page.
- Return null for anything you cannot read. Do not guess."""


class VisionClient:
    def __init__(
        self,
        endpoint: str,
        api_key: str,
        model: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key
        self.model = model
        self._transport = transport
        self.last_tokens = 0

    def read_page(self, png: bytes) -> dict[str, Any]:
        last_error: Exception | None = None
        self.last_tokens = 0
        for _ in range(MAX_ATTEMPTS):
            content = self._request(png)
            try:
                return json.loads(_strip_fences(content))
            except json.JSONDecodeError as exc:
                last_error = exc
        raise ExtractionError(f"OCR returned invalid JSON: {last_error}")

    def _request(self, png: bytes) -> str:
        image = base64.b64encode(png).decode("ascii")
        body = {
            "model": self.model,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": PAGE_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{image}"},
                        },
                    ],
                }
            ],
        }
        try:
            with httpx.Client(transport=self._transport, timeout=120) as client:
                response = client.post(
                    f"{self.endpoint}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=body,
                )
            response.raise_for_status()
            payload = response.json()
            usage = payload.get("usage") or {}
            tokens = int(usage.get("total_tokens") or 0)
            self.last_tokens += tokens
            logger.info("OCR page used %s tokens (%s prompt, %s completion)",
                        tokens, usage.get("prompt_tokens"), usage.get("completion_tokens"))
            return payload["choices"][0]["message"]["content"]
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            raise ExtractionError(f"OCR request failed: {exc}") from exc


def has_text_layer(text: str) -> bool:
    return bool(text.strip())


def render_pages(path: Path) -> list[bytes]:
    pdf = pdfium.PdfDocument(str(path))
    images = []
    for index in range(len(pdf)):
        bitmap = pdf[index].render(scale=RENDER_SCALE)
        buffer = io.BytesIO()
        bitmap.to_pil().save(buffer, format="PNG")
        images.append(buffer.getvalue())
    return images


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
    return stripped.strip()
