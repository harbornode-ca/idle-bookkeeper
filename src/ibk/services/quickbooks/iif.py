from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


def decode_iif(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252")


@dataclass
class IifDocument:
    sections: dict[str, list[dict[str, str]]] = field(default_factory=dict)
    transactions: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _row_dict(header: list[str], row: list[str]) -> dict[str, str]:
    values = row[1:]
    out: dict[str, str] = {}
    for index, column in enumerate(header):
        out[column] = values[index] if index < len(values) else ""
    return out


def parse_iif(data: bytes) -> IifDocument:
    text = decode_iif(data)
    reader = csv.reader(io.StringIO(text), delimiter="\t")
    doc = IifDocument()
    headers: dict[str, list[str]] = {}
    current_trns: dict | None = None
    for raw in reader:
        if not raw or not raw[0]:
            continue
        record = raw[0].strip()
        if record.startswith("!"):
            name = record[1:].strip()
            if name in ("TRNS", "SPL", "ENDTRNS"):
                headers[name] = [c.strip() for c in raw[1:]]
            elif name:
                headers[name] = [c.strip() for c in raw[1:]]
            continue
        if record.startswith("END"):
            current_trns = None
            continue
        header = headers.get(record)
        if header is None:
            doc.warnings.append(f"Skipped row without a header: {record}")
            continue
        values = _row_dict(header, raw)
        if record == "TRNS":
            current_trns = {"trns": values, "splits": []}
            doc.transactions.append(current_trns)
        elif record == "SPL":
            if current_trns is not None:
                current_trns["splits"].append(values)
            else:
                doc.warnings.append("SPL row outside a transaction block")
        else:
            doc.sections.setdefault(record, []).append(values)
    return doc


def parse_money(value: str) -> Decimal | None:
    text = (value or "").strip().replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def format_money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def format_date_qb(iso_date: str, date_format: str) -> str:
    year, month, day = iso_date.split("-")
    if date_format == "DD/MM/YYYY":
        return f"{day}/{month}/{year}"
    if date_format == "YYYY-MM-DD":
        return iso_date
    return f"{month}/{day}/{year}"


TRNS_COLUMNS = ["TRNSTYPE", "DATE", "ACCNT", "NAME", "AMOUNT", "DOCNUM", "MEMO"]
SPL_COLUMNS = [
    "TRNSTYPE",
    "DATE",
    "ACCNT",
    "NAME",
    "AMOUNT",
    "DOCNUM",
    "MEMO",
    "INVITEM",
    "PRICE",
    "PAYMETH",
    "LINKTYPE",
    "LINKREFNUM",
]


@dataclass
class TxnBlock:
    trns_type: str
    date: str
    account: str
    name: str
    amount_cents: int
    splits: list[dict] = field(default_factory=list)
    docnum: str = ""
    memo: str = ""


def _escape(value: object) -> str:
    text = str(value or "")
    if any(ch in text for ch in ('\t', '"')):
        return '"' + text.replace('"', '""') + '"'
    return text


def render_iif(blocks: list[TxnBlock], date_format: str) -> bytes:
    from datetime import date as _date

    today = _date.today().isoformat()
    lines = [
        "!" + "\t".join(["HDR", "PROD", "VER", "REL", "IIFVER", "DATE", "TIME", "ACCNTNT", "ACCNTNTSPLITTIME"]),
        "\t".join(["HDR", "IBK", "Version 1", "Release 1", "1", format_date_qb(today, date_format), "0", "N", "0"]),
        "!" + "\t".join(["TRNS"] + TRNS_COLUMNS),
        "!" + "\t".join(["SPL"] + SPL_COLUMNS),
        "!ENDTRNS",
    ]
    for block in blocks:
        date = format_date_qb(block.date, date_format)
        lines.append(
            "\t".join(
                _escape(v)
                for v in [
                    "TRNS",
                    block.trns_type,
                    date,
                    block.account,
                    block.name,
                    format_money(block.amount_cents),
                    block.docnum,
                    block.memo,
                ]
            )
        )
        for split in block.splits:
            lines.append(
                "\t".join(
                    _escape(v)
                    for v in [
                        "SPL",
                        block.trns_type,
                        date,
                        split.get("account", ""),
                        split.get("name", ""),
                        format_money(split.get("amount_cents", 0)),
                        split.get("docnum", ""),
                        split.get("memo", block.memo),
                        split.get("invitem", ""),
                        split.get("price", ""),
                        split.get("paymeth", ""),
                        split.get("linktype", ""),
                        split.get("linkrefnum", ""),
                    ]
                )
            )
        lines.append("ENDTRNS")
    return ("\r\n".join(lines) + "\r\n").encode("cp1252", errors="replace")
