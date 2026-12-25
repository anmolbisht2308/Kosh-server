"""Readable names, one row per holding and fund fees."""

from kosh_api import enrich
from kosh_api.imports import plan_from_name
from kosh_api.prices import parse_amfi


def test_cas_names_are_cleaned():
    assert enrich.clean_cas_name("123D - Kotak Mid Cap Fund Direct Growth") == "Kotak Mid Cap Fund Direct Growth"
    assert enrich.clean_cas_name("PPFAS AM PVT LTD#PPFAS MF PARAG PARIKH FLEXI CAP FUND") == "Parag Parikh Flexi Cap Fund"
    assert enrich.clean_cas_name("MOTILAL OSWAL AMC LTD#MOTILAL OSWAL MF\x02 MOTILAL OSWAL MIDCAP 30") == "Motilal Oswal Midcap 30"
    assert enrich.clean_cas_name("BHARAT ELECTRONICS LIMITED#EQ SH WITH FACE VALUE RE.1/-") == "Bharat Electronics Limited"


def test_company_names_come_from_nse():
    assert enrich.company_name("Tata Consultancy Services Limited") == "Tata Consultancy Services"
    assert enrich.company_name("HDFC BANK LIMITED") == "HDFC Bank"
    assert enrich.company_name(None) is None


def test_etf_detection_and_scheme_short_names():
    assert enrich.is_etf("Nippon India ETF Gold BeES")
    assert enrich.is_etf("Tata Silver Exchange Traded Fund")
    assert not enrich.is_etf("Parag Parikh Flexi Cap Fund")
    assert enrich.scheme_short("Kotak Mid Cap Fund - Direct Plan - Growth") == "Kotak Mid Cap Fund"


def test_blank_plan_is_unknown_not_regular():
    assert plan_from_name("Motilal Oswal Midcap Fund") is None
    assert plan_from_name("Kotak Mid Cap Fund Regular Growth") == "regular"
    text = "Open Ended Schemes(Equity Scheme - Mid Cap Fund)\n\nMotilal Oswal Mutual Fund\n127042;INF247L01445;-;Motilal Oswal Midcap Fund;;;122.5;03-Dec-2026\n104908;INF174K01DS9;-;Kotak Mid Cap Fund;Regular Plan;Growth;141.7;03-Dec-2026\n"
    rows = {r["_id"]: r for r in parse_amfi(text)}
    assert rows["INF247L01445"]["plan"] is None
    assert rows["INF174K01DS9"]["plan"] == "regular"


def test_same_isin_in_two_accounts_is_one_position():
    lots = [
        {"id": "eq:INE040A01034:••4321", "isin": "INE040A01034", "name": "HDFC Bank", "qty": 30, "value": 25860, "day_change": 100, "account": "INDstocks"},
        {"id": "eq:INE040A01034:••1116", "isin": "INE040A01034", "name": "HDFC Bank", "qty": 30, "value": 25860, "day_change": 100, "account": "Groww"},
        {"id": "eq:INE154A01025:••4321", "isin": "INE154A01025", "name": "ITC", "qty": 56, "value": 16744, "account": "INDstocks"},
    ]
    out = enrich.consolidate(lots, "stock")
    assert len(out) == 2
    hdfc = out[0]
    assert hdfc["qty"] == 60 and hdfc["value"] == 51720 and hdfc["day_change"] == 200
    assert [l["account"] for l in hdfc["lots"]] == ["INDstocks", "Groww"]


def test_gain_only_counts_lots_with_a_cost():
    funds = [
        {"id": "mf:X:1", "isin": "X", "name": "Fund", "units": 10, "value": 1200, "cost": 1000, "held_in": "folio"},
        {"id": "mf:X:demat", "isin": "X", "name": "Fund", "units": 5, "value": 600, "cost": None, "held_in": "demat"},
    ]
    pos = enrich.consolidate(funds, "mf")[0]
    assert pos["value"] == 1800 and pos["cost"] == 1000 and pos["gain"] == 200 and pos["cost_complete"] is False


def test_fees_and_estimated_regular_saving():
    funds = [
        {"id": "mf:D", "isin": "D", "name": "Direct fund", "plan": "direct", "value": 100000},
        {"id": "mf:R", "isin": "R", "name": "Regular fund", "plan": "regular", "value": 50000},
        {"id": "mf:E", "isin": "E", "name": "Some ETF", "plan": "etf", "value": 10000},
    ]
    metas = {"D": {"expense_ratio": 0.007}}
    twins = {"R": {"expense_ratio": 0.006, "name": "Regular fund - Direct"}}
    c = enrich.costs(funds, metas, twins, gaps={"R": 0.009})
    rows = {r["isin"]: r for r in c["rows"]}
    assert rows["D"]["yearly"] == 700 and not rows["D"]["estimated"]
    assert rows["R"]["estimated"] and rows["R"]["expense_ratio"] == 0.015 and rows["R"]["saving"] == 450
    assert "E" not in rows  # no expense ratio published for it here
    assert c["yearly"] == 1450 and c["switch_saving"] == 450


def test_fund_category_cap_split_follows_sebi_rules():
    from kosh_api.exposure import fund_cap_split

    assert fund_cap_split("Kotak Mid Cap Fund", "Equity Scheme - Mid Cap Fund")[1] >= 0.65  # SEBI: ≥65% mid caps
    assert fund_cap_split("Bandhan Small Cap Fund", "Equity Scheme - Small Cap Fund")[2] >= 0.65
    assert fund_cap_split("Nippon India Large Cap Fund", "Equity Scheme - Large Cap Fund")[0] >= 0.80
    assert fund_cap_split("Invesco India Large & Mid Cap Fund", "Equity Scheme - Large & Mid Cap Fund")[:2] == (0.50, 0.42)
    assert all(abs(sum(s) - 1) < 1e-9 for s in [fund_cap_split("x", c) for c in ("Flexi Cap Fund", "Multi Cap Fund", "Sectoral/ Thematic")])
    assert fund_cap_split("Some Gold ETF", "Other Scheme - Gold ETF") is None


def test_reference_lists_parse():
    from kosh_api.exposure import parse_nifty_csv

    rows = parse_nifty_csv("Company Name,Industry,Symbol,Series,ISIN Code\nHDFC Bank Ltd.,Financial Services,HDFCBANK,EQ,INE040A01034\n")
    assert rows["INE040A01034"] == {"industry": "Financial Services", "symbol": "HDFCBANK", "company": "HDFC Bank Ltd."}


def test_us_stocks_count_as_international_equity(monkeypatch):
    """US shares held directly are equity abroad: in geography and the equity total, not in India's size bands."""
    import asyncio

    from kosh_api import exposure

    class Cursor:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class Refs:
        def find(self, q):
            return Cursor()

    class DB:
        stock_ref = Refs()

    monkeypatch.setattr(exposure, "db", DB())
    stocks = [{"name": "HDFC Bank", "isin": "INE040A01034", "value": 400_000.0}]
    funds = [
        {"name": "Parag Parikh Flexi Cap", "asset": "equity", "category": "Equity Scheme - Flexi Cap Fund", "value": 500_000.0},
        {"name": "Motilal Oswal Nasdaq 100 FoF", "asset": "international", "value": 42_524.0},
    ]
    us = [{"name": "Alphabet Class A", "symbol": "GOOGL", "value": 15_704.0}, {"name": "Vertiv Holdings", "symbol": "VRT", "value": 134_789.0}]
    x = asyncio.run(exposure.compute(funds, stocks, us))
    geo = {g["key"]: g for g in x["geography"]}
    assert x["equity_value"] == 1_093_017.0 and x["india_equity"] == 900_000.0 and x["us_value"] == 150_493.0
    assert geo["international"]["value"] == 193_017.0 and geo["international"]["share"] == round(193_017 / 1_093_017, 4)
    assert [(p["key"], p["value"], p["count"]) for p in geo["international"]["parts"]] == [("us_stocks", 150_493.0, 2), ("funds", 42_524.0, 1)]
    assert round(sum(m["value"] for m in x["market_cap"]), 2) == 900_000.0  # size bands stay Indian
    assert x["coverage"] == round(550_493 / 1_093_017, 4)
    us_rows = [c for c in x["companies"] if c.get("abroad")]
    assert {c["symbol"] for c in us_rows} == {"GOOGL", "VRT"} and all(c["cap"] is None for c in us_rows)
    # without US shares nothing changes from before
    y = asyncio.run(exposure.compute(funds, stocks))
    assert y["us_value"] == 0 and [p["key"] for p in {g["key"]: g for g in y["geography"]}["international"]["parts"]] == ["funds"]
