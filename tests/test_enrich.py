"""Readable names, one row per holding, statement history and fund fees."""

from kosh_api import enrich
from kosh_api.normalize import plan_from_name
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


def test_statement_history_and_mix_are_read():
    text = """Month-Year Portfolio Valuation
Nov 2025 6,13,128.59
Dec 2025 6,96,834.56 83,705.97 13.65
Oct 2026 11,91,899.20 16,898.60 1.44
Asset Class Value Percentage
Equity 4,19,963.28 35.23
Mutual Fund Folios 5,54,024.59 46.48
Mutual Funds Held in Demat Form 2,17,911.33 18.28
"""
    assert enrich.history_from_text(text) == [{"month": "2025-11", "value": 613128.59}, {"month": "2025-12", "value": 696834.56}, {"month": "2026-10", "value": 1191899.2}]
    assert enrich.mix_from_text(text) == {"equity": 419963.28, "mf_folios": 554024.59, "mf_demat": 217911.33}


def test_same_isin_in_two_accounts_is_one_position():
    lots = [
        {"id": "eq:INE040A01034:••8806", "isin": "INE040A01034", "name": "HDFC Bank", "qty": 30, "value": 25860, "day_change": 100, "account": "INDstocks"},
        {"id": "eq:INE040A01034:••1116", "isin": "INE040A01034", "name": "HDFC Bank", "qty": 30, "value": 25860, "day_change": 100, "account": "Groww"},
        {"id": "eq:INE154A01025:••8806", "isin": "INE154A01025", "name": "ITC", "qty": 56, "value": 16744, "account": "INDstocks"},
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
