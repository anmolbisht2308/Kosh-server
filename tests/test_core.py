import io
import zipfile
from datetime import date

from kosh_api.analytics import xirr
from kosh_api.normalize import cash_flow
from kosh_api.prices import option_key, parse_amfi, parse_bhavcopy, scheme_base


# ---------------- XIRR ----------------
def test_xirr_simple_year():
    r = xirr([(date(2025, 1, 1), -100_000), (date(2026, 1, 1), 112_000)])
    assert abs(r - 0.12) < 0.001


def test_xirr_monthly_sip():
    flows = [(date(2025, m, 1), -10_000) for m in range(1, 13)]
    flows.append((date(2026, 1, 1), 130_000))
    r = xirr(flows)
    assert 0.14 < r < 0.18  # ~15.6%


def test_xirr_needs_both_signs():
    assert xirr([(date(2025, 1, 1), -100)]) is None
    assert xirr([(date(2025, 1, 1), 100), (date(2025, 6, 1), 100)]) is None


def test_cash_flow_signs_ignore_statement_sign_convention():
    assert cash_flow("PURCHASE_SIP", 5000) == -5000
    assert cash_flow("PURCHASE", -5000) == -5000
    assert cash_flow("REDEMPTION", -2000) == 2000
    assert cash_flow("DIVIDEND_PAYOUT", 300) == 300
    assert cash_flow("DIVIDEND_REINVEST", 300) is None


# ---------------- AMFI ----------------
AMFI = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date

Open Ended Schemes(Equity Scheme - Mid Cap Fund)

HDFC Mutual Fund

118989;INF179K01XQ0;-;HDFC Mid Cap Fund;Direct Plan;Growth Option;231.351;23-Nov-2026
105758;INF179K01CR2;-;HDFC Mid Cap Fund;Regular Plan;Growth Option;208.386;23-Nov-2026

Open Ended Schemes(Debt Scheme - Liquid Fund)

Old Style AMC

100001;INF000A01AA1;-;Old Liquid Fund - Direct Plan - Growth;;;1500.5;23-Nov-2026
100002;INF000A01AB9;-;Old Liquid Fund - Regular Plan - Growth;;;1490.1;23-Nov-2026
"""


def test_parse_amfi_both_layouts():
    rows = {r["_id"]: r for r in parse_amfi(AMFI)}
    assert rows["INF179K01CR2"]["plan"] == "regular" and rows["INF179K01XQ0"]["plan"] == "direct"
    assert rows["INF179K01CR2"]["base"] == rows["INF179K01XQ0"]["base"] == "hdfc mid cap fund"
    assert rows["INF179K01CR2"]["asset"] == "equity" and rows["INF179K01CR2"]["amc"] == "HDFC Mutual Fund"
    assert rows["INF000A01AB9"]["plan"] == "regular" and rows["INF000A01AA1"]["plan"] == "direct"
    assert rows["INF000A01AB9"]["base"] == rows["INF000A01AA1"]["base"]
    assert rows["INF000A01AB9"]["asset"] == "debt"
    assert rows["INF179K01CR2"]["price"] == 208.386 and rows["INF179K01CR2"]["date"] == "2026-11-23"


def test_option_and_base():
    assert option_key("Growth Option") == option_key("GROWTH") == "growth"
    assert option_key("Monthly IDCW Payout") == "idcw monthly payout"
    assert scheme_base("Axis ELSS Tax Saver Fund - Regular Plan - Growth") == scheme_base("Axis ELSS Tax Saver Fund - Direct Plan - Growth")


# ---------------- NSE ----------------
def test_parse_bhavcopy_prefers_eq_series():
    csv_text = (
        "TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,LastPric,PrvsClsgPric\n"
        "2026-11-23,2026-11-23,CM,NSE,STK,1,INE002A01018,RELIANCE,BL,,,,,RELIANCE IND,1,1,1,1349.00,1,1340\n"
        "2026-11-23,2026-11-23,CM,NSE,STK,2,INE002A01018,RELIANCE,EQ,,,,,RELIANCE IND,1,1,1,1351.00,1,1340.50\n"
        "2026-11-23,2026-11-23,CM,NSE,ETF,3,INF000000000,SOMEETF,EQ,,,,,ETF,1,1,1,10,1,10\n"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("bhav.csv", csv_text)
    rows = parse_bhavcopy(buf.getvalue())
    assert len(rows) == 1
    assert rows[0]["price"] == 1351.0 and rows[0]["prev_price"] == 1340.5 and rows[0]["symbol"] == "RELIANCE"


def test_etf_market_price_never_overwrites_its_nav(monkeypatch):
    """An ETF's ISIN is in both the AMFI NAV file and the NSE bhavcopy. Demat units are worth the
    NSE close (as on the statement); folio units are worth the NAV; neither source overwrites the other."""
    import asyncio

    from kosh_api import analytics, prices

    etf = {"_id": "INF247L01AP3", "kind": "stock", "symbol": "MON100", "series": "EQ", "price": 296.98, "prev_price": 298.89, "date": "2026-11-23"}
    assert prices._nse_update(etf) == {"$set": {"exchange": {"symbol": "MON100", "series": "EQ", "price": 296.98, "prev_price": 298.89, "date": "2026-11-23"}}}
    stock = {"_id": "INE040A01034", "kind": "stock", "price": 817.8, "date": "2026-11-23"}
    assert prices._nse_update(stock) == {"$set": stock}

    doc = {"_id": "INF247L01AP3", "kind": "mf", "price": 242.8249, "date": "2026-11-23", "exchange": etf | {"_id": None}}

    async def latest(isins):
        return {"INF247L01AP3": doc}

    monkeypatch.setattr(prices, "latest", latest)
    h = {
        "mf": [
            {"id": "a", "isin": "INF247L01AP3", "name": "MON100", "units": 96.0, "nav": 285.17, "value": 27376.32, "held_in": "demat", "as_of": "2026-10-31"},
            {"id": "b", "isin": "INF247L01AP3", "name": "MON100", "units": 10.0, "nav": 240.0, "value": 2400.0, "held_in": "folio", "as_of": "2026-10-31"},
        ],
        "stocks": [], "bonds": [], "nps": None,
    }
    v = asyncio.run(analytics.value_holdings(h))
    demat, folio = v["mf"]
    assert demat["price"] == 296.98 and demat["value"] == round(96 * 296.98, 2)
    assert demat["day_change"] == round(96 * (296.98 - 298.89), 2)
    assert folio["price"] == 242.8249 and folio["value"] == round(10 * 242.8249, 2)


def test_rate_limit_key_ignores_spoofed_forwarded_for():
    from types import SimpleNamespace

    from kosh_api.security import client_ip

    req = lambda xff: SimpleNamespace(headers={"x-forwarded-for": xff} if xff else {}, client=SimpleNamespace(host="9.9.9.9"))  # noqa: E731
    # Cloud Run appends the real address last; whatever the caller sent comes first
    assert client_ip(req("10.0.0.1, 203.0.113.7")) == "203.0.113.7"
    assert client_ip(req("10.0.0.2, 203.0.113.7")) == "203.0.113.7"
    assert client_ip(req(None)) == "9.9.9.9"


def test_only_failed_attempts_count_toward_the_limit():
    import pytest
    from fastapi import HTTPException

    from kosh_api.security import RateLimiter

    lim = RateLimiter(limit=3, window=60)
    for _ in range(10):
        lim.guard("ok")  # successful logins never lock anyone out
    for _ in range(3):
        lim.guard("bad")
        lim.hit("bad")
    with pytest.raises(HTTPException):
        lim.guard("bad")
