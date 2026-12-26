"""The finder's quizzes and engines, without a database: every path has an answer, limits are respected,
and the picks make sense for clear-cut answers."""

from datetime import UTC, datetime

import pytest

from kosh_api import cardfinder, finder, fundfinder
from kosh_api.quiz import Option, Question, Quiz

CARD_PATHS = list(cardfinder.QUIZ.paths())
FUND_PATHS = list(fundfinder.QUIZ.paths())


# ---------------- the quiz walker ----------------
def test_every_path_is_listed_once_and_each_is_a_complete_valid_answer():
    for quiz, paths in ((cardfinder.QUIZ, CARD_PATHS), (fundfinder.QUIZ, FUND_PATHS)):
        keys = [Quiz.key(a) for a in paths]
        assert len(keys) == len(set(keys))
        for a in paths:
            assert quiz.clean(a) == a  # nothing missing, nothing extra
            assert quiz.next_question(a) is None
    assert len(CARD_PATHS) == 870
    assert len(FUND_PATHS) == 96


def test_clean_drops_answers_the_path_never_asks_and_refuses_missing_or_made_up_ones():
    q = cardfinder.QUIZ
    a = {"need": "shopping", "fee": "free", "shop_where": "amazon", "upi": "no", "spend": "mid"}
    assert q.clean({**a, "travel_perk": "lounge", "junk": "x"}) == a
    assert q.clean({k: v for k, v in a.items() if k != "shop_where"}) is None
    assert q.clean({**a, "fee": "₹1"}) is None


def test_a_question_cannot_depend_on_a_later_one():
    with pytest.raises(AssertionError):
        Quiz("bad", [Question("a", "A?", (Option("x", "X"),), when={"b": ("y",)}), Question("b", "B?", (Option("y", "Y"),))])


def test_branching_follows_the_answers():
    q = fundfinder.QUIZ
    assert q.next_question({"goal": "park"}).id == "horizon_park"
    assert q.next_question({"goal": "park", "horizon_park": "u6m"}).id == "priority"  # no 'how would you react to a fall'
    assert q.next_question({"goal": "tax"}).id == "drop"


# ---------------- cards ----------------
@pytest.mark.parametrize("a", CARD_PATHS[::7])
def test_every_card_path_gets_a_card_within_its_limits_or_says_why_not(a):
    r = cardfinder.recommend(a)
    pick = cardfinder.BY_ID[r["pick"]["id"]]
    notes = " ".join(r["notes"])
    if not cardfinder._fits_fee(pick, a["fee"]):
        assert "fee range" in notes
    if a["upi"] == "yes" and not pick["upi"]:
        assert "UPI" in notes
    assert r["pick"]["why"] and r["disclaimer"]
    assert len({r["pick"]["id"], *(o["id"] for o in r["others"])}) == 1 + len(r["others"])


def test_all_card_paths_have_a_pick_and_invite_only_cards_need_high_spend_and_any_fee():
    for a in CARD_PATHS:
        r = cardfinder.recommend(a)
        for c in [r["pick"], *r["others"]]:
            if cardfinder.BY_ID[c["id"]]["invite"]:
                assert a["fee"] == "any" and a["spend"] == "high"


def pick(**a):
    return cardfinder.recommend(cardfinder.QUIZ.clean(a))["pick"]["id"]


def test_clear_cut_card_answers():
    assert pick(need="shopping", fee="free", shop_where="amazon", upi="no", spend="mid") == "amazon-pay-icici"
    assert pick(need="shopping", fee="u2000", shop_where="food", upi="no", spend="mid") == "swiggy-hdfc"
    assert pick(need="bills", fee="u2000", bill_type="fuel", fuel_brand="bpcl", upi="no", spend="mid") == "bpcl-sbi-octane"
    assert pick(need="bills", fee="u500", bill_type="fuel", fuel_brand="iocl", upi="no", spend="mid") == "indianoil-hdfc"
    assert pick(need="travel", fee="u2000", travel_perk="train", upi="yes", spend="low") == "irctc-sbi"
    assert pick(need="travel", fee="u2000", travel_perk="miles", airline="indigo", flights="regular", upi="no", spend="mid") == "indigo-hdfc"
    assert pick(need="travel", fee="u5000", travel_perk="hotel", upi="no", spend="mid") == "marriott-hdfc"
    assert cardfinder.BY_ID[pick(need="travel", fee="any", travel_perk="forex", upi="no", spend="high")]["forex"] == 0


def test_fees_waived_at_your_spend_are_not_charged():
    card = cardfinder.BY_ID["sbi-cashback"]  # ₹999, waived at ₹2 lakh a year
    assert cardfinder.fee_due(card, 10_000) == 999
    assert cardfinder.fee_due(card, 30_000) == 0


def test_lounges_that_need_a_monthly_spend_count_only_when_you_spend_that_much():
    scapia = cardfinder.BY_ID["scapia-federal"]
    a = {"need": "travel", "fee": "free", "travel_perk": "lounge", "flights": "regular", "upi": "no"}
    assert cardfinder.value(scapia, {**a, "spend": "low"})["perks"] == 0
    assert cardfinder.value(scapia, {**a, "spend": "mid"})["perks"] > 0


# ---------------- funds ----------------
def test_amfi_categories_and_names_map_to_finder_categories():
    b = fundfinder.bucket_of
    assert b("Equity Scheme - Flexi Cap Fund", "Parag Parikh Flexi Cap Fund") == "flexi_cap"
    assert b("Equity Scheme - Large & Mid Cap Fund", "X Large & Mid Cap Fund") == "large_mid"
    assert b("Equity Scheme - Large Cap Fund", "X Large Cap Fund") == "large_cap"
    assert b("Equity Schemes - Mid Cap Fund", "X Mid Cap Fund") == "mid_cap"
    assert b("Index Funds - Equity Funds", "UTI Nifty 50 Index Fund") == "index_n50"
    assert b("Index Funds - Equity Funds", "UTI Nifty Next 50 Index Fund") is None
    assert b("Index Funds - Equity Funds", "360 ONE ELSS Tax Saver Nifty 50 Index Fund") == "elss"
    assert b("Income/Debt Oriented Schemes - Ultra Short Term Fund", "X Ultra Short Term Fund") == "ultra_short"
    assert b("Income/Debt Oriented Schemes - Ultra Short to Short Term Fund", "X Fund") is None
    assert b("Income/Debt Oriented Schemes - Short Term Fund", "X Short Term Fund") == "short_duration"
    assert b("Debt Scheme - Liquid Fund", "X Liquid Fund") == "liquid"
    assert b("Equity Scheme - ELSS", "BOI Mid Cap Tax Fund Series 1") is None  # closed-ended series
    assert b("Equity Scheme - Sectoral/ Thematic", "X Banking Fund") is None


def fund(isin, bucket, house, r1=0.07, r3=0.12, r5=0.14, er=0.008, aum=5000, vol=0.12, name=None):
    return {"_id": isin, "bucket": bucket, "name": name or f"{house} {bucket}", "house": house, "r1": r1, "r3": r3, "r5": r5,
            "er": er, "aum_cr": aum, "vol": vol, "risk": "Very High Risk", "start": "2013-01-01"}


UNIVERSE = [
    fund("F1", "flexi_cap", "Alpha", r5=0.19, er=0.009, aum=90_000, vol=0.15),
    fund("F2", "flexi_cap", "Beta", r5=0.15, er=0.004, aum=8_000, vol=0.10),
    fund("F3", "flexi_cap", "Gamma", r5=0.17, er=0.007, aum=40_000, vol=0.20),
    fund("F4", "flexi_cap", "Tiny", r5=0.30, aum=20),  # too small to recommend when there's a choice
    fund("M1", "mid_cap", "Alpha", r5=0.24),
    fund("M2", "mid_cap", "Delta", r5=0.22),
    fund("E1", "elss", "Alpha", r5=0.18),
    fund("E2", "elss", "Beta", r5=0.16),
    fund("E3", "elss", "Gamma", r5=0.17),
    fund("L1", "liquid", "Alpha", r1=0.069, r3=None, r5=None, er=0.002, vol=0.003),
    fund("O1", "overnight", "Beta", r1=0.062, r3=None, r5=None, er=0.001, vol=0.001),
    fund("N1", "index_n50", "Beta", r5=0.13, er=0.001),
]


def test_fund_picks_follow_the_priority_and_never_repeat_a_fund_house():
    a = {"goal": "wealth", "horizon_wealth": "10_plus", "drop": "more"}
    by = lambda p: [x["isin"] for x in fundfinder.recommend({**a, "priority": p}, UNIVERSE)["picks"]]  # noqa: E731
    assert by("returns") == ["F1", "M2"]  # M1 is the better mid cap but Alpha is already the top pick
    assert by("steady")[0] == "F2"
    assert by("big")[0] == "F1"
    tax = fundfinder.recommend({"goal": "tax", "drop": "hold", "priority": "returns"}, UNIVERSE)
    assert [p["isin"] for p in tax["picks"]] == ["E1", "E3"]
    assert any("old tax regime" in n for n in tax["notes"])


def test_cost_first_swaps_to_index_funds_and_says_so():
    r = fundfinder.recommend({"goal": "wealth", "horizon_wealth": "5_10", "drop": "hold", "priority": "cost"}, UNIVERSE)
    assert r["picks"][0]["isin"] == "N1"
    assert any("index funds" in n for n in r["notes"])


def test_money_needed_soon_never_goes_into_shares():
    for a in FUND_PATHS:
        cats = fundfinder.plan_for(a)
        if a["goal"] == "park" or a.get("horizon_goal") == "1_3":
            assert all(fundfinder.BUCKETS[c]["kind"] == fundfinder.DEBT for c in cats), a


def test_every_fund_path_gets_two_picks_from_a_full_universe():
    universe = [fund(f"{b}{i}", b, f"House{i}") for b in fundfinder.BUCKETS for i in range(3)]
    for a in FUND_PATHS:
        r = fundfinder.recommend(a, universe)
        assert len(r["picks"]) == 2, a
        assert r["picks"][0]["house"] != r["picks"][1]["house"]


def test_no_fund_data_says_so_instead_of_guessing():
    assert fundfinder.recommend(FUND_PATHS[0], [])["status"] == "no_data"


def test_young_funds_have_no_five_year_return_even_if_the_source_reports_zero():
    now = datetime(2026, 12, 27, tzinfo=UTC)
    meta = {"short_name": "New Fund", "fund_name": "AXIS Mutual Fund", "start_date": "2024-01-10", "returns": {"1y": 0.08, "3y": 0.0, "5y": 0.0}}
    row = finder.fund_row({"_id": "X", "name": "New Fund - Direct Growth", "bucket": "flexi_cap"}, meta, now)
    assert (row["r1"], row["r3"], row["r5"]) == (0.08, None, None)
    assert row["house"] == "Axis Mutual Fund"
    assert finder.house_name("PPFAS Mutual Fund") == "PPFAS Mutual Fund"
