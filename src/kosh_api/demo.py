"""A realistic sample portfolio (real ISINs and tickers, made-up investor) so people can try Kosh without a statement.

Units are chosen so values land near the NAVs of late 2026; live prices take over when available.
"""

from __future__ import annotations

from datetime import date, timedelta

from .normalize import cash_flow


def _sip(start: date, months: int, amount: float, start_nav: float, end_nav: float) -> tuple[list[dict], float]:
    txns, units = [], 0.0
    for i in range(months):
        d = start + timedelta(days=30 * i)
        nav = start_nav + (end_nav - start_nav) * (i / max(1, months - 1)) * (0.92 + 0.08 * ((i * 7) % 5) / 4)
        u = round(amount / nav, 3)
        units += u
        txns.append({"date": d.isoformat(), "type": "PURCHASE_SIP", "amount": amount, "units": u, "nav": round(nav, 4), "flow": cash_flow("PURCHASE_SIP", amount)})
    return txns, round(units, 3)


def _fund(fid: str, name: str, isin: str, amfi: str, amc: str, folio: str, plan: str, start: date, months: int, sip: float, start_nav: float, nav: float, as_of: str) -> dict:
    txns, units = _sip(start, months, sip, start_nav, nav)
    return {
        "id": fid, "kind": "mf", "held_in": "folio", "name": name, "isin": isin, "amfi": amfi, "amc": amc, "folio": folio,
        "units": units, "nav": nav, "value": round(units * nav, 2), "cost": round(sip * months, 2), "as_of": as_of,
        "plan": plan, "transactions": txns,
    }


def _account(acc_id: str, label: str, broker: str, kind: str, as_of: str, holdings: dict, currency: str = "INR") -> dict:
    for k in ("mf", "stocks", "bonds", "us"):
        holdings.setdefault(k, [])
        for x in holdings[k]:
            x["account"], x["account_id"] = label, acc_id
    total = sum(x.get("value") or 0 for k in ("mf", "stocks", "bonds") for x in holdings[k]) + sum(x.get("value_usd") or 0 for x in holdings["us"])
    return {
        "id": acc_id, "key": f"demo-{acc_id}", "label": label, "broker": broker, "kind": kind, "filename": f"Sample {label}",
        "as_of": as_of, "counts": {k: len(v) for k, v in holdings.items()}, "total": round(total, 2), "currency": currency, "unmatched_funds": 0,
        "holdings": holdings,
    }


def demo_portfolio(today: date | None = None) -> list[dict]:
    """Three sample accounts: mutual fund folios with SIP history, an Indian demat and a US stocks account."""
    today = today or date.today()
    as_of = (today - timedelta(days=3)).isoformat()
    s36 = today - timedelta(days=30 * 36)
    s24 = today - timedelta(days=30 * 24)
    mf = [
        _fund("mf:INF879O01027:DEMO1", "Parag Parikh Flexi Cap Fund - Direct Plan - Growth", "INF879O01027", "122639", "PPFAS Mutual Fund", "DEMO1", "direct", s36, 36, 10000, 58.0, 95.4, as_of),
        _fund("mf:INF179K01CR2:DEMO2", "HDFC Mid Cap Fund - Regular Plan - Growth", "INF179K01CR2", "105758", "HDFC Mutual Fund", "DEMO2", "regular", s36, 36, 5000, 120.0, 208.4, as_of),
        _fund("mf:INF200K01180:DEMO3", "SBI Large Cap Fund - Regular Plan - Growth", "INF200K01180", "103504", "SBI Mutual Fund", "DEMO3", "regular", s24, 24, 5000, 78.0, 96.4, as_of),
        _fund("mf:INF769K01010:DEMO4", "Mirae Asset Large Cap Fund - Regular Plan - Growth", "INF769K01010", "107578", "Mirae Asset Mutual Fund", "DEMO4", "regular", s24, 24, 3000, 98.0, 117.3, as_of),
        _fund("mf:INF174K01153:DEMO5", "Kotak Large Cap Fund - Regular Plan - Growth", "INF174K01153", "114458", "Kotak Mahindra Mutual Fund", "DEMO5", "regular", s24, 24, 2000, 480.0, 585.8, as_of),
        _fund("mf:INF179K01XD8:DEMO6", "HDFC Corporate Bond Fund - Direct Plan - Growth", "INF179K01XD8", "118987", "HDFC Mutual Fund", "DEMO6", "direct", s24, 12, 10000, 32.0, 35.3, as_of),
    ]
    stocks_raw = [
        ("INE002A01018", "RELIANCE", "Reliance Industries Ltd", 40, 1351.0, 1180.0),
        ("INE040A01034", "HDFCBANK", "HDFC Bank Ltd", 120, 817.8, 760.0),
        ("INE467B01029", "TCS", "Tata Consultancy Services Ltd", 15, 2460.0, 3400.0),
        ("INE009A01021", "INFY", "Infosys Ltd", 30, 1103.4, 1450.0),
        ("INE154A01025", "ITC", "ITC Ltd", 200, 301.0, 330.0),
        ("INE090A01021", "ICICIBANK", "ICICI Bank Ltd", 25, 1585.5, 1050.0),
        ("INE397D01024", "BHARTIARTL", "Bharti Airtel Ltd", 10, 2128.5, 1200.0),
    ]
    stocks = [
        {"id": f"eq:{isin}:demo", "kind": "stock", "name": name, "isin": isin, "symbol": sym, "qty": float(q), "price": p, "value": round(q * p, 2), "cost": round(q * avg, 2), "as_of": as_of}
        for isin, sym, name, q, p, avg in stocks_raw
    ]
    us_raw = [("VOO", "Vanguard S&P 500 ETF", 1.5, 640.0, 560.0), ("AAPL", "Apple", 2.0, 270.0, 215.0), ("MSFT", "Microsoft", 1.0, 480.0, 410.0)]
    us = [
        {"id": f"us:{sym}:demous", "kind": "us", "name": name, "symbol": sym, "qty": q, "price_usd": p, "value_usd": round(q * p, 2), "cost_usd": round(q * avg, 2), "fx": 88.0, "as_of": as_of}
        for sym, name, q, p, avg in us_raw
    ]
    return [
        _account("demomf", "Sample fund app mutual funds", "Sample fund app", "mf", as_of, {"mf": mf}),
        _account("demoeq", "Sample broker ••4821", "Sample broker", "demat", as_of, {"stocks": stocks}),
        _account("demous", "Sample US broker ••7310", "Sample US broker", "us", as_of, {"us": us}, "USD"),
    ]
