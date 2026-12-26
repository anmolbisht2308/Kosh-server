"""Fixed deposits, added by hand: no statement Kosh reads lists them, so the person types in what the bank's
FD receipt says (amount, rate, start and maturity dates, how interest is paid) and Kosh works out what it is
worth today and at maturity.

The maths follows how Indian banks quote FDs:
  - cumulative (reinvestment) deposits compound, quarterly unless the receipt says otherwise:
        value = P × (1 + r/n)^(n × years)
  - "simple" is for short deposits a bank pays simple interest on: P × (1 + r × years)
  - payout deposits (monthly / quarterly interest paid to your bank account) stay at the principal; the
    interest already paid out is shown separately and isn't counted again in your net worth.
After maturity the value stays at the maturity amount (the money is in your bank, or renewed).

All of these are estimates from the person's own figures: tax deducted at source, penalties for breaking a
deposit early and a bank's own day-count rules can make the bank's number differ by a little.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Compounding = Literal["quarterly", "monthly", "half_yearly", "yearly", "simple"]
Payout = Literal["cumulative", "monthly", "quarterly"]
PERIODS = {"monthly": 12, "quarterly": 4, "half_yearly": 2, "yearly": 1}
MAX_DEPOSITS = 50


class DepositIn(BaseModel):
    bank: str = Field(min_length=1, max_length=60)
    label: str | None = Field(default=None, max_length=40)  # "Tax saver", "Emergency fund", a receipt number…
    principal: float = Field(gt=0, le=1e10)
    rate: float = Field(gt=0, le=20)  # % a year
    start: date
    maturity: date
    compounding: Compounding = "quarterly"
    payout: Payout = "cumulative"

    @field_validator("bank", "label")
    @classmethod
    def _tidy(cls, v: str | None) -> str | None:
        v = " ".join((v or "").split())
        return v or None

    @model_validator(mode="after")
    def _dates(self) -> "DepositIn":
        if not self.bank:
            raise ValueError("Enter the bank's name")
        if self.maturity <= self.start:
            raise ValueError("The maturity date must be after the start date")
        if (self.maturity - self.start).days > 366 * 30:
            raise ValueError("A fixed deposit can't run for more than 30 years")
        if self.start.year < 1990:
            raise ValueError("Check the start date")
        return self


def _years(a: date, b: date) -> float:
    return max(0.0, (b - a).days / 365.0)


def grow(principal: float, rate: float, years: float, compounding: str) -> float:
    r = rate / 100
    if compounding == "simple":
        return principal * (1 + r * years)
    n = PERIODS.get(compounding, 4)
    return principal * (1 + r / n) ** (n * years)


def value(fd: dict, today: date) -> dict:
    """One deposit as the dashboard shows it: today's value, what it pays at maturity, interest so far."""
    start, maturity = date.fromisoformat(fd["start"]), date.fromisoformat(fd["maturity"])
    p, rate = float(fd["principal"]), float(fd["rate"])
    upto = min(max(today, start), maturity)
    payout = fd.get("payout") or "cumulative"
    if payout == "cumulative":
        now = grow(p, rate, _years(start, upto), fd.get("compounding") or "quarterly")
        at_maturity = grow(p, rate, _years(start, maturity), fd.get("compounding") or "quarterly")
        paid_out = 0.0
    else:  # interest goes to the bank account as it is earned; the deposit itself stays at the principal
        now, at_maturity = p, p
        paid_out = p * rate / 100 * _years(start, upto)
    matured = today >= maturity
    name = fd["bank"] + (f" · {fd['label']}" if fd.get("label") else "")
    return {
        "id": fd["id"],
        "kind": "fd",
        "name": name,
        "bank": fd["bank"],
        "label": fd.get("label"),
        "principal": round(p, 2),
        "rate": rate,
        "start": fd["start"],
        "maturity": fd["maturity"],
        "compounding": fd.get("compounding") or "quarterly",
        "payout": payout,
        "value": round(now, 2),
        "maturity_value": round(at_maturity, 2),
        "interest": round(now - p, 2),
        "interest_paid_out": round(paid_out, 2) if paid_out else None,
        "cost": round(p, 2),
        "gain": round(now - p, 2),
        "days_left": max(0, (maturity - today).days),
        "matured": matured,
        "day_change": 0.0,
        "lots": [{"id": fd["id"], "account": fd.get("account") or "Fixed deposits", "account_id": fd.get("account_id"), "held_in": "deposit", "value": round(now, 2), "cost": round(p, 2)}],
    }
