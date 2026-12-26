"""Fixed deposit maths: what a deposit is worth today and at maturity, the way Indian banks quote it."""

from datetime import date

import pytest
from pydantic import ValidationError

from kosh_api import deposits

FD = {"id": "fd:t", "bank": "SBI", "principal": 100000, "rate": 7, "start": "2025-01-01", "maturity": "2026-01-01", "compounding": "quarterly", "payout": "cumulative"}


def test_cumulative_compounds_quarterly_like_a_bank_calculator():
    v = deposits.value(FD, date(2026, 6, 1))
    assert v["maturity_value"] == pytest.approx(107185.9, abs=1)  # ₹1,00,000 at 7% for a year, quarterly
    assert v["value"] == v["maturity_value"] and v["matured"] and v["days_left"] == 0


def test_halfway_through_and_before_it_starts():
    half = deposits.value(FD, date(2025, 7, 2))
    assert 103400 < half["value"] < 103600 and half["days_left"] == 183
    assert deposits.value(FD, date(2024, 6, 1))["value"] == 100000


def test_payout_deposits_stay_at_the_principal_and_report_interest_paid():
    v = deposits.value({**FD, "payout": "quarterly"}, date(2025, 7, 2))
    assert v["value"] == 100000 and v["maturity_value"] == 100000
    assert v["interest_paid_out"] == pytest.approx(3490, abs=5)


def test_simple_interest_and_other_compounding():
    assert deposits.value({**FD, "compounding": "simple"}, date(2026, 1, 1))["value"] == pytest.approx(107000, abs=1)
    assert deposits.value({**FD, "compounding": "yearly"}, date(2026, 1, 1))["value"] == pytest.approx(107000, abs=1)
    assert deposits.value({**FD, "compounding": "monthly"}, date(2026, 1, 1))["value"] == pytest.approx(107229, abs=2)


@pytest.mark.parametrize("bad", [
    {"maturity": "2024-12-31"},  # before it starts
    {"rate": 0}, {"rate": 25}, {"principal": -5}, {"principal": 0},
    {"bank": "   "}, {"maturity": "2060-01-02"}, {"compounding": "daily"}, {"payout": "weekly"},
])
def test_impossible_deposits_are_refused(bad):
    body = {k: FD[k] for k in ("bank", "principal", "rate", "start", "maturity", "compounding", "payout")} | bad
    with pytest.raises(ValidationError):
        deposits.DepositIn(**body)
