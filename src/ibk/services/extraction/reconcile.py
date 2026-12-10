from __future__ import annotations

from dataclasses import dataclass

from ibk.services.extraction.models import ParsedStatement
from ibk.services.extraction.parsing import format_money_cents


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def reconcile(statement: ParsedStatement, account_type: str) -> list[Check]:
    debits = [t for t in statement.transactions if t.direction == "debit"]
    credits = [t for t in statement.transactions if t.direction == "credit"]
    debit_sum = sum(t.amount_cents for t in debits)
    credit_sum = sum(t.amount_cents for t in credits)

    checks: list[Check] = []
    if statement.debit_total_cents is None or statement.credit_total_cents is None:
        checks.append(Check("summary totals", False, "debit or credit total not found"))
    else:
        checks.append(_compare("debit total", debit_sum, statement.debit_total_cents, money=True))
        checks.append(_compare("credit total", credit_sum, statement.credit_total_cents, money=True))
    if statement.debit_count is not None:
        checks.append(_compare("debit count", len(debits), statement.debit_count))
    if statement.credit_count is not None:
        checks.append(_compare("credit count", len(credits), statement.credit_count))

    if None not in (statement.opening_cents, statement.closing_cents):
        if account_type == "Credit":
            expected = statement.opening_cents + debit_sum - credit_sum
        else:
            expected = statement.opening_cents - debit_sum + credit_sum
        checks.append(_compare("balance", expected, statement.closing_cents, money=True))
    else:
        checks.append(Check("balance", False, "opening or closing balance not found"))
    return checks


def is_reconciled(checks: list[Check]) -> bool:
    return bool(checks) and all(check.ok for check in checks)


def describe(checks: list[Check]) -> str:
    failed = [check for check in checks if not check.ok]
    if not failed:
        return "Reconciled"
    return "; ".join(f"{check.name}: {check.detail}" for check in failed)


def _compare(name: str, computed: int, expected: int, money: bool = False) -> Check:
    if computed == expected:
        return Check(name, True, "matches")
    fmt = format_money_cents if money else str
    return Check(name, False, f"found {fmt(computed)}, statement shows {fmt(expected)}")
