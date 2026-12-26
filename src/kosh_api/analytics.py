"""Portfolio maths: live values, XIRR, allocation and plain-language insights.

Insights are facts about the investor's own holdings (costs, concentration, staleness).
Kosh never tells anyone what to buy or sell.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta

from . import crypto, deposits, enrich, exposure, prices
from .db import db


# ---------------- XIRR ----------------
def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Annualised return for dated cash flows (paid in < 0, received > 0). None if it can't be solved."""
    flows = [(d, a) for d, a in flows if a]
    if len(flows) < 2 or not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    flows.sort()
    t0 = flows[0][0]
    years = [((d - t0).days / 365.0, a) for d, a in flows]
    if years[-1][0] < 1 / 365:
        return None

    def npv(r: float) -> float:
        return sum(a / (1 + r) ** t for t, a in years)

    def d_npv(r: float) -> float:
        return sum(-t * a / (1 + r) ** (t + 1) for t, a in years)

    r = 0.1
    for _ in range(60):  # Newton
        f, df = npv(r), d_npv(r)
        if df == 0:
            break
        nr = r - f / df
        if nr <= -0.9999 or nr > 100:
            break
        if abs(nr - r) < 1e-9:
            return nr
        r = nr
    lo, hi = -0.9999, 10.0  # bisection fallback
    flo, fhi = npv(lo), npv(hi)
    if flo * fhi > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        fm = npv(mid)
        if abs(fm) < 1e-7:
            return mid
        if flo * fm < 0:
            hi, fhi = mid, fm
        else:
            lo, flo = mid, fm
    return (lo + hi) / 2


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


# ---------------- live valuation ----------------
def _is_international(name: str | None, category: str | None) -> bool:
    t = f"{name or ''} {category or ''}".lower()
    return bool(re.search(r"s&p 500|nasdaq|hang seng|nyse|fang|global|international|overseas|us equity|world|china|japan|taiwan|emerging market|europe", t))


def _fresh(price_doc: dict | None, as_of: str | None) -> bool:
    if not price_doc or not price_doc.get("price"):
        return False
    pd = price_doc.get("date")
    return not as_of or not pd or pd >= as_of


async def value_holdings(h: dict) -> dict:
    """Attach live price, value, day change and asset class to each holding."""
    isins = [x["isin"] for x in h["mf"] + h["stocks"] if x.get("isin")]
    live = await prices.latest(isins)
    today = datetime.now(UTC) + timedelta(hours=5, minutes=30)

    mf_out = []
    for m in h["mf"]:
        p = live.get(m.get("isin") or "")
        item = dict(m)
        item["asset"] = (p or {}).get("asset") or "equity"
        item["category"] = (p or {}).get("category")
        if p and p.get("plan"):
            item["plan"] = p["plan"]
        elif not item.get("plan"):
            item["plan"] = None
        if enrich.is_etf((p or {}).get("name") or m.get("name"), (p or {}).get("category")):
            item["plan"] = "etf"  # ETFs trade on the exchange: there is no Direct/Regular choice
        if _is_international((p or {}).get("name") or m.get("name"), (p or {}).get("category")):
            item["asset"] = "international"
        item["statement_name"] = m.get("name")
        item["name"] = enrich.display_name(m, p)
        if m.get("held_in") == "demat" and _fresh((p or {}).get("exchange"), m.get("as_of")):
            # an ETF in demat: what it would sell for on NSE, as the statement values it
            x = p["exchange"]
            item["price"] = x["price"]
            item["price_date"] = x.get("date")
            item["price_source"] = "nse"
            item["value"] = round(m["units"] * x["price"], 2)
            if x.get("prev_price"):
                item["day_change"] = round(m["units"] * (x["price"] - x["prev_price"]), 2)
        elif _fresh(p, m.get("as_of")):
            item["price"] = p["price"]
            item["price_date"] = p.get("date")
            item["value"] = round(m["units"] * p["price"], 2)
            if p.get("prev_price"):
                item["day_change"] = round(m["units"] * (p["price"] - p["prev_price"]), 2)
        else:
            item["price"] = m.get("nav")
            item["price_date"] = m.get("as_of")
        if item.get("cost"):
            item["gain"] = round(item["value"] - item["cost"], 2)
        if item["asset"] == "gold" and "silver" in f"{item.get('name') or ''} {m.get('name') or ''}".lower():
            item["asset"] = "silver"
        item["xirr"] = fund_xirr(item, today.date())
        item.pop("transactions", None)
        item["has_transactions"] = bool(m.get("transactions"))
        mf_out.append(item)

    stocks_out = []
    for s in h["stocks"]:
        p = live.get(s.get("isin") or "")
        item = dict(s)
        item["asset"] = "stocks"
        item["statement_name"] = s.get("name")
        item["name"] = enrich.display_name(s, p)
        if _fresh(p, s.get("as_of")):
            item["price"] = p["price"]
            item["price_date"] = p.get("date")
            item["value"] = round(s["qty"] * p["price"], 2)
            item["symbol"] = item.get("symbol") or p.get("symbol")
            if p.get("prev_price"):
                item["day_change"] = round(s["qty"] * (p["price"] - p["prev_price"]), 2)
        else:
            item["price_date"] = s.get("as_of")
        if item.get("cost"):
            item["gain"] = round(item["value"] - item["cost"], 2)
        stocks_out.append(item)

    us_out = []
    if h.get("us"):
        fx = await prices.usd_inr()
        quotes = await prices.us_quotes([u["symbol"] for u in h["us"]])
        for u in h["us"]:
            q = quotes.get(u["symbol"])
            item = dict(u)
            rate = fx or u.get("fx") or 0.0
            item["asset"] = "us"
            item["fx"] = rate
            if q and (not u.get("as_of") or not q.get("date") or q["date"] >= u["as_of"]):
                item["price_usd"] = q["price"]
                item["price_date"] = q.get("date")
                if q.get("prev_price"):
                    item["day_change"] = round(u["qty"] * (q["price"] - q["prev_price"]) * rate, 2)
            else:
                item["price_date"] = u.get("as_of")
            if item.get("name", "").upper() == u["symbol"] and q and q.get("name"):
                item["name"] = q["name"]
            item["value_usd"] = round(u["qty"] * (item.get("price_usd") or 0.0), 4) if item.get("price_usd") else u.get("value_usd") or 0.0
            item["value"] = round(item["value_usd"] * rate, 2)
            item["price"] = round((item.get("price_usd") or 0.0) * rate, 4) or None
            if u.get("cost_usd"):
                item["cost"] = round(u["cost_usd"] * rate, 2)  # at today's rate: the statement gives dollars only
                item["gain"] = round(item["value"] - item["cost"], 2)
            us_out.append(item)
    coins_out = []
    if h.get("crypto"):
        px = await crypto.quotes([c["coin"] for c in h["crypto"]])
        for c in h["crypto"]:
            q = px.get(c["coin"])
            if not q:
                continue  # no market price: not counted (keeps airdropped junk and dead tokens out of totals)
            item = dict(c)
            item["asset"] = "crypto"
            item["price"] = q["price"]
            item["price_date"] = (datetime.fromtimestamp(q["at"], UTC) + timedelta(hours=5, minutes=30)).date().isoformat() if q.get("at") else None
            item["price_source"] = "coingecko"
            item["value"] = round(c["qty"] * q["price"], 2)
            if item["value"] < 1:
                continue  # dust
            chg = q.get("change_pct")
            if chg is not None and chg > -100:
                item["day_change"] = round(item["value"] * chg / (100 + chg), 2)
            coins_out.append(item)
    return {"mf": mf_out, "stocks": stocks_out, "us": us_out, "crypto": coins_out, "bonds": h["bonds"], "nps": h["nps"], "_raw_mf": h["mf"]}


def fund_xirr(item: dict, today: date) -> float | None:
    flows = [(_d(t["date"]), t["flow"]) for t in item.get("transactions") or [] if t.get("flow") and _d(t["date"])]
    if not flows:
        return None
    flows.append((today, item["value"]))
    r = xirr(flows)
    return round(r, 4) if r is not None and -0.99 < r < 10 else None


def portfolio_xirr(raw_mf: list[dict], valued_mf: list[dict], today: date) -> float | None:
    values = {m["id"]: m["value"] for m in valued_mf}
    flows: list[tuple[date, float]] = []
    current = 0.0
    for m in raw_mf:
        txns = [(_d(t["date"]), t["flow"]) for t in m.get("transactions") or [] if t.get("flow") and _d(t["date"])]
        if not txns:
            continue
        flows += txns
        current += values.get(m["id"], 0.0)
    if not flows or current <= 0:
        return None
    flows.append((today, current))
    r = xirr(flows)
    return round(r, 4) if r is not None and -0.99 < r < 10 else None


# ---------------- summary + insights ----------------
ASSET_LABEL = {"stocks": "Stocks", "us": "US stocks", "crypto": "Crypto", "equity": "Equity funds", "international": "International funds", "debt": "Debt funds", "hybrid": "Hybrid funds", "gold": "Gold", "silver": "Silver", "bonds": "Bonds", "nps": "NPS", "fd": "Fixed deposits"}


# ---------------- asset classes for the overview chart ----------------
# Fixed order: it is also the colour order on the chart, so a class keeps its colour whatever else you hold.
CLASSES = [
    ("equity_in", "Indian equity"),
    ("global", "US & global"),
    ("silver", "Silver"),
    ("gold", "Gold"),
    ("crypto", "Crypto"),
    ("debt", "Debt, bonds & FDs"),
    ("hybrid", "Hybrid"),
    ("other", "NPS & other"),
]
_FUND_CLASS = {"equity": "equity_in", "international": "global", "gold": "gold", "silver": "silver", "debt": "debt", "hybrid": "hybrid"}
_ETF_SUB = {"equity_in": "ETFs", "global": "International ETFs", "gold": "Gold ETFs", "silver": "Silver ETFs", "debt": "Debt ETFs"}
_FUND_SUB = {"global": "International funds", "gold": "Gold funds", "silver": "Silver funds"}


def _invested(pos: dict) -> tuple[float, float]:
    """(what was paid, what that part is worth today), counting only lots whose statement gives a cost."""
    lots = pos.get("lots") or []
    costed = [l for l in lots if l.get("cost")]
    if costed:
        return sum(l["cost"] for l in costed), sum(l.get("value") or 0 for l in costed)
    if pos.get("cost"):
        return pos["cost"], pos.get("value") or 0
    return 0.0, 0.0


def breakdown(funds: list[dict], stocks: list[dict], us: list[dict], coins: list[dict], bonds: list[dict], nps: dict | None, total: float, fds: list[dict] | None = None) -> list[dict]:
    """Asset class → subcategories, each with value, share, invested (where known), gain and today's change."""
    groups: dict[str, dict[str, dict]] = {}

    def add(cls: str, sub: str, pos: dict) -> None:
        g = groups.setdefault(cls, {}).setdefault(sub, {"value": 0.0, "invested": 0.0, "invested_value": 0.0, "count": 0, "cost_known": 0, "day_change": 0.0})
        cost, cost_value = _invested(pos)
        g["value"] += pos.get("value") or 0
        g["invested"] += cost
        g["invested_value"] += cost_value
        g["count"] += 1
        g["cost_known"] += 1 if cost else 0
        g["day_change"] += pos.get("day_change") or 0

    for f in funds:
        cls = _FUND_CLASS.get(f.get("asset") or "", "equity_in")
        if f.get("plan") == "etf":
            sub = _ETF_SUB.get(cls, "ETFs")
        else:
            cat = (f.get("meta") or {}).get("fund_category") or (f.get("category") or "").split(" - ")[-1].strip()
            cat = re.sub(r"\bfund\b", "Fund", re.sub(r"\s*/\s*", "/", cat))  # AMFI spells some categories two ways
            sub = _FUND_SUB.get(cls) or cat or "Other funds"
        add(cls, sub, f)
    for x in stocks:
        add("equity_in", "Stocks", x)
    for x in us:
        add("global", "US stocks", x)
    for x in coins:
        add("crypto", x.get("name") or x.get("symbol") or "Coin", x)
    for b in bonds:
        add("debt", "Bonds", b)
    for d in fds or []:
        add("debt", "Fixed deposits", d)
    if nps and nps.get("value"):
        add("other", "NPS", nps)

    def finish(g: dict, key: str, label: str) -> dict:
        inv = round(g["invested"], 2)
        return {
            "key": key,
            "label": label,
            "value": round(g["value"], 2),
            "share": g["value"] / total if total else 0,
            "invested": inv or None,
            "invested_value": round(g["invested_value"], 2) if inv else None,
            "gain": round(g["invested_value"] - g["invested"], 2) if inv else None,
            "count": g["count"],
            "cost_known": g["cost_known"],
            "day_change": round(g["day_change"], 2),
        }

    out = []
    for key, label in CLASSES:
        subs = groups.get(key)
        if not subs:
            continue
        rows = [finish(g, f"{key}:{name}", name) for name, g in subs.items() if g["value"] > 0]
        if not rows:
            continue
        rows.sort(key=lambda r: -r["value"])
        whole = {k: sum(g[k] for g in subs.values()) for k in ("value", "invested", "invested_value", "count", "cost_known", "day_change")}
        cls = finish(whole, key, label)
        for r in rows:
            r["share_in_class"] = r["value"] / cls["value"] if cls["value"] else 0
        cls["subs"] = rows
        out.append(cls)
    return out


async def summarize(holdings: dict, statements: list[dict]) -> dict:
    """`statements` are the uploaded accounts (see normalize.uploads)."""
    v = await value_holdings(holdings)
    today = (datetime.now(UTC) + timedelta(hours=5, minutes=30)).date()

    # fund facts (expense ratio, risk, category, returns) for every fund and the Direct twin of each Regular one
    fund_isins = [m["isin"] for m in v["mf"] if m.get("isin")]
    regular_isins = [m["isin"] for m in v["mf"] if m.get("plan") == "regular" and m.get("isin")]
    twins = await prices.direct_isins(regular_isins) if regular_isins else {}
    metas = await enrich.fund_meta(fund_isins + list(twins.values()))
    for m in v["mf"]:
        meta = metas.get(m.get("isin") or "")
        if meta:
            m["meta"] = meta
            if m.get("plan") != "etf":
                m["plan"] = "direct" if meta.get("direct") else "regular"  # the fund's own disclosure wins
                if meta.get("short_name"):
                    m["name"] = meta["short_name"]

    funds = enrich.consolidate(v["mf"], "mf")
    stocks = enrich.consolidate(v["stocks"], "stock")
    us = enrich.consolidate(v["us"], "us")
    coins = enrich.consolidate(v["crypto"], "crypto")
    total_mf = sum(m["value"] for m in funds)
    total_st = sum(s["value"] for s in stocks)
    total_us = sum(x["value"] for x in us)
    total_crypto = sum(x["value"] for x in coins)
    total_bonds = sum(b["value"] for b in v["bonds"])
    total_nps = (v["nps"] or {}).get("value", 0.0)
    fds = sorted((deposits.value(x, today) for x in holdings.get("fd") or []), key=lambda d: d["maturity"])
    total_fd = sum(d["value"] for d in fds)
    total = total_mf + total_st + total_us + total_crypto + total_bonds + total_nps + total_fd

    alloc: dict[str, float] = defaultdict(float)
    for m in funds:
        alloc[m["asset"]] += m["value"]
    alloc["stocks"] += total_st
    alloc["us"] += total_us
    alloc["crypto"] += total_crypto
    alloc["bonds"] += total_bonds
    alloc["nps"] += total_nps
    alloc["fd"] += total_fd
    allocation = [{"key": k, "label": ASSET_LABEL.get(k, k.title()), "value": round(val, 2), "share": (val / total if total else 0)} for k, val in alloc.items() if val > 0]
    allocation.sort(key=lambda a: -a["value"])

    # by account: what each broker / the folios hold today
    acct: dict[str, dict] = {}
    kind_of = {s["id"]: s.get("kind") for s in statements}
    for pos in funds + stocks + us + coins + fds:
        for lot in pos["lots"]:
            label = lot.get("account") or "Mutual fund folios"
            a_ = acct.setdefault(label, {"label": label, "value": 0.0, "count": 0, "kind": kind_of.get(lot.get("account_id") or "")})
            a_["value"] += lot.get("value") or 0
            if pos.get("kind") == "crypto":  # one coin on several networks of a wallet is still one coin
                a_.setdefault("coins", set()).add(pos["id"])
                a_["count"] = len(a_["coins"])
            else:
                a_["count"] += 1
    accounts = []
    for label, a_ in acct.items():
        kind = a_["kind"] or ("folios" if "folio" in label.lower() else "demat")
        accounts.append({"label": label, "kind": "folios" if kind == "mf" else kind, "value": round(a_["value"], 2), "count": a_["count"], "statement": None})
    accounts.sort(key=lambda a: -a["value"])

    known_cost = [m for m in funds if m.get("cost")]
    invested = sum(m["cost"] for m in known_cost)
    cost_value = sum(sum(l.get("value") or 0 for l in m["lots"] if l.get("cost")) for m in known_cost)
    day_change = sum(x.get("day_change", 0.0) for x in funds + stocks + us + coins)
    st_cost = [x for x in stocks + us if x.get("cost")]
    st_invested = sum(x["cost"] for x in st_cost)
    st_cost_value = sum(sum(l.get("value") or 0 for l in x["lots"] if l.get("cost")) for x in st_cost)

    # movers today, by rupees
    movers = sorted((x for x in funds + stocks + us + coins if x.get("day_change")), key=lambda x: -abs(x["day_change"]))[:8]

    # statement history (12 months on CDSL/NSDL statements) + today's live value
    hist_map: dict[str, float] = {}
    for s in statements:
        for h in s.get("history") or []:
            hist_map[h["month"]] = h["value"]
    history = [{"month": k, "value": val} for k, val in sorted(hist_map.items())]

    # Regular plans: the Direct twin's name, and the actual 1-year return gap between the two plans
    twin_meta = {reg: metas.get(dir_) for reg, dir_ in twins.items() if metas.get(dir_)}
    for f in funds:
        t = twin_meta.get(f.get("isin") or "")
        if f.get("plan") == "regular" and t and t.get("short_name") and not f.get("meta"):
            f["name"] = t["short_name"]
            f["direct_twin"] = {"name": t.get("name"), "expense_ratio": t.get("expense_ratio")}
    need_gap = [f["isin"] for f in funds if f.get("plan") == "regular" and f.get("isin") in twin_meta and not (metas.get(f["isin"]) or {}).get("expense_ratio")]
    gaps: dict[str, float] = {}
    if need_gap:
        try:
            res = await asyncio.wait_for(asyncio.gather(*(prices.plan_gap(i) for i in need_gap)), timeout=8)
            gaps = {i: g["diff"] for i, g in zip(need_gap, res) if g and g.get("diff") is not None}
        except (asyncio.TimeoutError, Exception):
            gaps = {}
    fees = enrich.costs(funds, metas, twin_meta, gaps)

    # sector and market-cap tags on each stock (official AMFI / NSE reference data)
    refs = {d["_id"]: d async for d in db.stock_ref.find({"_id": {"$in": [x["isin"] for x in stocks if x.get("isin")]}})}
    for x in stocks:
        r = refs.get(x.get("isin") or "") or {}
        x["sector"], x["cap"] = r.get("industry"), r.get("cap")
    look = await exposure.compute(funds, stocks, us)

    insights = await build_insights({**v, "mf": funds, "stocks": stocks, "us": us, "crypto": coins}, total, statements, today, fees)
    soon = [d for d in fds if not d["matured"] and d["days_left"] <= 30]
    if soon:  # a fact about the person's own deposits; what to do with the money is theirs to decide
        insights.insert(0, {"id": "fd-maturing", "tone": "info", "title": f"{len(soon)} fixed deposit{'s' if len(soon) > 1 else ''} mature{'' if len(soon) > 1 else 's'} in the next 30 days",
                            "body": "Your bank will pay out or renew these on the maturity date, depending on the instruction you gave when opening them.",
                            "rows": [{"name": d["name"], "value": d["maturity_value"], "detail": f"matures {d['maturity']}"} for d in soon]})
    fx = (us[0].get("fx") if us else None) or 0.0
    at_statement = sum(m.get("value") or 0.0 for m in holdings["mf"] + holdings["stocks"] + holdings["bonds"]) + total_nps + sum((x.get("value_usd") or 0.0) * fx for x in holdings.get("us") or []) + total_crypto + total_fd
    return {
        "total": round(total, 2),
        "statement_value": round(at_statement, 2),
        "statement_date": max((s.get("as_of") or "" for s in statements if s.get("kind") != "crypto"), default="") or None,
        "day_change": round(day_change, 2),
        "day_change_pct": round(day_change / (total - day_change), 5) if total - day_change else None,
        "mf": {
            "value": round(total_mf, 2),
            "invested": round(invested, 2),
            "invested_value": round(cost_value, 2),
            "gain": round(cost_value - invested, 2),
            "cost_known_for": len(known_cost),
            "count": len(funds),
            "lots": len(v["mf"]),
        },
        "stocks": {"value": round(total_st, 2), "count": len(stocks), "lots": len(v["stocks"])},
        "us": {"value": round(total_us, 2), "count": len(us), "lots": len(v["us"]), "usd_inr": fx or None, "value_usd": round(sum(x.get("value_usd") or 0 for x in us), 2)},
        "fd": {"value": round(total_fd, 2), "count": len(fds), "invested": round(sum(d["principal"] for d in fds), 2), "maturity_value": round(sum(d["maturity_value"] for d in fds), 2)},
        "crypto": {"value": round(total_crypto, 2), "count": len(coins), "lots": len(v["crypto"]), "wallets": sum(1 for s in statements if s.get("kind") == "crypto")},
        "equity_gain": {"invested": round(st_invested, 2), "invested_value": round(st_cost_value, 2), "gain": round(st_cost_value - st_invested, 2), "cost_known_for": len(st_cost)},
        "xirr": portfolio_xirr(v["_raw_mf"], v["mf"], today),
        "allocation": allocation,
        "breakdown": breakdown(funds, stocks, us, coins, v["bonds"], v["nps"], total, fds),
        "accounts": accounts,
        "history": history,
        "movers": [{"id": x["id"], "name": x["name"], "kind": x.get("kind"), "day_change": x["day_change"], "value": x["value"]} for x in movers],
        "costs": fees,
        "exposure": look,
        "holdings": {"mf": funds, "stocks": stocks, "us": us, "crypto": coins, "bonds": v["bonds"], "nps": v["nps"], "fd": fds},
        "insights": insights,
    }


async def build_insights(v: dict, total: float, statements: list[dict], today: date, fees: dict | None = None) -> list[dict]:
    out: list[dict] = []
    if total <= 0:
        return out

    # 1. Regular plans: the extra expense ratio, in rupees a year (expense ratios from the fund's own disclosure)
    regular = [m for m in v["mf"] if m.get("plan") == "regular" and m["value"] > 0]
    saving_rows = [r for r in (fees or {}).get("rows", []) if r.get("saving")]
    if saving_rows:
        yearly = sum(r["saving"] for r in saving_rows)
        out.append({
            "id": "regular-plans",
            "tone": "warn",
            "title": f"Regular plans cost you about ₹{yearly:,.0f} more a year",
            "body": f"{len(saving_rows)} of your funds are Regular plans. They charge a higher expense ratio than the Direct plan of the same fund, because it includes a distributor's commission. This is the difference on what you hold today.",
            "rows": [{"name": r["name"], "value": r["value"], "yearly": r["saving"], "detail": f"{r['expense_ratio']:.2%} vs {r['direct_expense_ratio']:.2%} Direct"} for r in sorted(saving_rows, key=lambda r: -r["saving"])],
        })
    elif regular:
        out.append({"id": "regular-plans", "tone": "info", "title": f"{len(regular)} Regular plan{'s' if len(regular) > 1 else ''} in your funds", "body": "Regular plans include a distributor commission. The Direct plan of the same fund has a lower expense ratio.", "rows": [{"name": m["name"], "value": m["value"]} for m in regular]})

    # 1b. the same holding sitting in more than one place
    split = [x for x in v["mf"] + v["stocks"] + v.get("us", []) if len(x.get("lots") or []) > 1]  # a coin on several networks of one wallet isn't "split"
    if split:
        out.append({
            "id": "split-holdings",
            "tone": "info",
            "title": f"{len(split)} holding{'s are' if len(split) > 1 else ' is'} spread across accounts",
            "body": "The same fund or share sits in more than one demat account or folio. Kosh shows it once; consolidating can make tracking and taxes simpler.",
            "rows": [{"name": x["name"], "value": x["value"], "detail": f"{len(x['lots'])} places"} for x in split],
        })

    # 2. one stock or fund holding a big share of everything
    every = [(x["name"], x["value"]) for x in v["mf"] + v["stocks"] + v.get("us", []) + v.get("crypto", [])]
    every.sort(key=lambda t: -t[1])
    if every and every[0][1] / total >= 0.25 and len(every) > 1:
        out.append({"id": "concentration", "tone": "warn", "title": f"{every[0][0]} is {every[0][1] / total:.0%} of everything", "body": "A single holding this large means its ups and downs drive your whole portfolio.", "rows": []})
    if v["stocks"]:
        st_total = sum(s["value"] for s in v["stocks"])
        top5 = sum(s["value"] for s in sorted(v["stocks"], key=lambda s: -s["value"])[:5])
        if st_total and len(v["stocks"]) > 5:
            out.append({"id": "stock-top5", "tone": "info", "title": f"Your top 5 stocks are {top5 / st_total:.0%} of your Indian shares", "body": f"You hold {len(v['stocks'])} Indian stocks across your demat accounts.", "rows": []})

    # 3. several funds in the same category usually hold many of the same shares
    by_cat: dict[str, dict[str, str]] = defaultdict(dict)
    for m in v["mf"]:
        if m.get("category") and m["asset"] == "equity" and m.get("plan") != "etf":
            label = m["name"] + (" (Regular)" if m.get("plan") == "regular" else "")
            by_cat[m["category"].split(" - ")[-1].strip()][m.get("isin") or m["id"]] = label
    for cat, funds_in in by_cat.items():
        if len(funds_in) >= 3:
            out.append({"id": f"same-category:{cat}", "tone": "info", "title": f"{len(funds_in)} funds in {cat}", "body": "Funds in the same category often own many of the same companies, so holding several adds less variety than it seems.", "rows": [{"name": n} for n in sorted(funds_in.values())]})

    # 4. statements too old for live prices to cover new purchases
    old = [s for s in statements if s.get("as_of") and (today - date.fromisoformat(s["as_of"])).days > 45]
    if old:
        out.append({
            "id": "stale",
            "tone": "info",
            "title": f"{len(old)} of your statements {'is' if len(old) == 1 else 'are'} over 45 days old",
            "body": "Prices are live, but anything you bought or sold since then isn't counted. Download a fresh holdings statement from that app and upload it; it replaces the old one.",
            "rows": [{"name": s["label"], "detail": f"as of {s['as_of']}"} for s in old],
        })
    return out
