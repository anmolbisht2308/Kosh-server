"""Make a statement readable: clean names, one row per holding, fund facts, fees and history.

CAS statements print names the way registrars store them ("EQUITY SHARES WITH FACE VALUE RE. 1/- AFTER HD…",
"LTD#MIRAE ASSET MF-…", "123D - Kotak Mid Cap Fund…"). We show the official NSE company name or AMFI scheme
name instead, merge the same ISIN held in several accounts into one position, and attach free fund facts
(expense ratio, risk, category, returns) from Kuvera's public scheme data.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import httpx

from .db import db

log = logging.getLogger("kosh.enrich")

# ---------------- names ----------------
_ACRONYMS = {
    "HDFC", "ICICI", "SBI", "ITC", "NHPC", "NTPC", "ONGC", "BHEL", "BEL", "IRFC", "IRCTC", "TCS", "HCL", "LIC", "IDFC", "RBL", "BLS", "GMR",
    "HPL", "VA", "DLM", "KFIN", "MRF", "ABB", "SKF", "UPL", "PNB", "IOC", "BPCL", "HPCL", "GAIL", "NMDC", "SAIL", "IDBI", "AU", "DLF", "L&T",
    "LTIMINDTREE", "JSW", "ACC", "TVS", "CDSL", "NSDL", "BSE", "MCX", "CESC", "SJVN", "IREDA", "RVNL", "IRCON", "HUDCO", "PFC", "REC", "UTI",
    "ETF", "MF", "AMC", "S&P", "NASDAQ", "US", "PSU", "ELSS", "FOF", "IT", "II", "III", "IV",
}
_LOWER = {"and", "of", "the", "for", "in", "on", "&"}


def _titleish(text: str) -> str:
    words = []
    for i, w in enumerate(text.split()):
        bare = re.sub(r"[^A-Za-z&]", "", w).upper()
        if bare in _ACRONYMS:
            words.append(w.upper())
        elif i and w.lower() in _LOWER:
            words.append(w.lower())
        else:
            words.append(w[:1].upper() + w[1:].lower())
    return " ".join(words)


def company_name(nse_name: str | None) -> str | None:
    """'HDFC BANK LIMITED' -> 'HDFC Bank'. NSE names are the cleanest source we have."""
    if not nse_name:
        return None
    n = re.sub(r"\b(LIMITED|LTD\.?)\s*$", "", nse_name.strip(), flags=re.I).strip(" .-")
    n = re.sub(r"\bThe\s*$", "", n).strip()
    return _titleish(n) if n.isupper() else n


_CAS_JUNK = [
    r"\bAFTER\s+(SUB[\s-]?DIVISION|SPLIT|BONUS|CONSOLIDATION)\b",
    r"\b(NEW\s+)?EQ(UITY|TY)?\s+SH(ARES?)?\b.*$",
    r"\bEQ\s+SH\b.*$",
    r"\bWITH\s+FACE\s+VALUE\b.*$",
    r"\bOF\s+RE?S?\.?\s*\d+/?-?.*$",
    r"\b-?\s*NEW\s*$",
]


def clean_cas_name(raw: str | None) -> str:
    """Best effort when there's no official name: drop registrar codes, AMC prefixes and share-class noise."""
    n = re.sub(r"[\x00-\x1f]", " ", raw or "").strip()
    n = re.sub(r"^[A-Z0-9]{1,6}\s+-\s+", "", n)  # folio scheme codes like '123D - '
    if "#" in n:
        before, after = n.split("#", 1)
        # funds: 'PPFAS AM PVT LTD#PPFAS MF PARAG PARIKH…' (AMC first); shares: 'BHARAT ELECTRONICS LIMITED#EQ SH…'
        n = after if re.search(r"\b(AM|AMC|ASSET MANAGEMENT|MUTUAL FUND|MF)\b|\bAM\s+(PVT\s+)?LTD\b", before, flags=re.I) else before
    n = re.sub(r"^[A-Z &]+ MF[\s-]+", "", n)  # 'MIRAE ASSET MF-' prefix
    for pat in _CAS_JUNK:
        n = re.sub(pat, "", n, flags=re.I).strip(" -#,.")
    n = re.sub(r"\s+", " ", n).strip(" -#")
    return (_titleish(n) if n.isupper() else n) or (raw or "").strip()


def is_etf(name: str | None, category: str | None = None) -> bool:
    t = f"{name or ''} {category or ''}".lower()
    return bool(re.search(r"\betf\b|exchange traded|\bbees\b", t))


def scheme_short(amfi_name: str | None) -> str | None:
    """'Kotak Mid Cap Fund - Direct Plan - Growth' -> 'Kotak Mid Cap Fund' (plan and option shown separately)."""
    if not amfi_name:
        return None
    n = re.sub(r"\s*[-–(]\s*(direct|regular)\b.*$", "", amfi_name, flags=re.I)
    n = re.sub(r"\s*[-–(]\s*(growth|idcw|dividend)\b.*$", "", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" -")
    return (_titleish(n) if n.isupper() else n) or amfi_name


def display_name(h: dict, price: dict | None, meta: dict | None = None) -> str:
    if h.get("kind") == "stock":
        return company_name((price or {}).get("company")) or company_name((price or {}).get("name")) or clean_cas_name(h.get("name"))
    if meta and meta.get("short_name") and not is_etf(h.get("name"), (price or {}).get("category")):
        return meta["short_name"]
    return scheme_short((price or {}).get("name")) or clean_cas_name(h.get("name"))


# ---------------- fund facts (Kuvera public scheme data, via mf.captnemo.in) ----------------
KUVERA_URL = "https://mf.captnemo.in/kuvera/{isin}"
META_TTL = timedelta(days=7)
_UA = {"user-agent": "Kosh/1.0 (+https://kosh.anmolbisht.com)"}


def _num(x) -> float | None:
    """Kuvera sends some numbers as strings ('0.69')."""
    try:
        return float(x) if x not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _meta_from_kuvera(d: dict) -> dict:
    r = d.get("returns") or {}
    pct = lambda x: round(_num(x) / 100, 4) if _num(x) is not None else None  # noqa: E731
    return {
        "short_name": d.get("short_name"),
        "name": d.get("name"),
        "expense_ratio": round(_num(d.get("expense_ratio")) / 100, 5) if _num(d.get("expense_ratio")) is not None else None,
        "expense_ratio_date": d.get("expense_ratio_date"),
        "direct": d.get("direct") == "Y",
        "fund_category": d.get("fund_category"),
        "category": d.get("category"),
        "risk": d.get("crisil_rating"),
        "aum_cr": round(_num(d.get("aum")) / 10, 1) if _num(d.get("aum")) is not None else None,  # Kuvera reports lakhs
        "manager": d.get("fund_manager"),
        "start_date": d.get("start_date"),
        "returns": {"1y": pct(r.get("year_1")), "3y": pct(r.get("year_3")), "5y": pct(r.get("year_5")), "as_of": r.get("date")},
        "fund_house": d.get("fund_house"),
        "fund_name": d.get("fund_name"),
        "volatility": round(_num(d.get("volatility")) / 100, 4) if _num(d.get("volatility")) is not None else None,
        "since_launch": pct(r.get("inception")),
    }


async def _fetch_meta(client: httpx.AsyncClient, isin: str) -> dict | None:
    try:
        r = await client.get(KUVERA_URL.format(isin=isin), follow_redirects=True)
        if r.status_code != 200:
            return None
        d = r.json()
        d = d[0] if isinstance(d, list) and d else d
        return _meta_from_kuvera(d) if isinstance(d, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


async def fund_meta(isins: list[str], budget: float = 6.0) -> dict[str, dict]:
    """Cached fund facts by ISIN. Missing or stale ones are fetched within `budget` seconds; the rest next time."""
    isins = sorted({i for i in isins if i and i.startswith("INF")})
    if not isins:
        return {}
    now = datetime.now(UTC)
    cached = {d["_id"]: d async for d in db.fund_meta.find({"_id": {"$in": isins}})}
    # facts saved before we kept volatility are fetched again once
    due = [i for i in isins if i not in cached or (now - cached[i]["at"].replace(tzinfo=UTC)) > META_TTL
           or (cached[i].get("meta") and "volatility" not in cached[i]["meta"])]
    if due:
        async def work():
            async with httpx.AsyncClient(timeout=8, headers=_UA) as client:
                sem = asyncio.Semaphore(6)

                async def one(isin: str):
                    async with sem:
                        m = await _fetch_meta(client, isin)
                    if m is not None:
                        doc = {"_id": isin, "meta": m, "at": now}
                        await db.fund_meta.replace_one({"_id": isin}, doc, upsert=True)
                        cached[isin] = doc
                    elif isin not in cached:  # remember misses too, so we don't hammer the API every load
                        await db.fund_meta.replace_one({"_id": isin}, {"_id": isin, "meta": None, "at": now}, upsert=True)

                await asyncio.gather(*(one(i) for i in due))

        try:
            await asyncio.wait_for(work(), timeout=budget)
        except asyncio.TimeoutError:
            log.info("fund facts: %d still loading", len(due))
    return {i: d["meta"] for i, d in cached.items() if d.get("meta")}


# ---------------- one row per holding ----------------
def consolidate(items: list[dict], kind: str) -> list[dict]:
    """Same ISIN in several demat accounts / folios -> one position with a per-account breakdown in `lots`."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for x in items:
        groups[x.get("isin") or (x.get("symbol") if kind == "us" else x.get("coin") if kind == "crypto" else None) or x["id"]].append(x)
    out = []
    for key, lots in groups.items():
        first = max(lots, key=lambda x: x.get("value") or 0)
        qty_key = "units" if kind == "mf" else "qty"
        value = sum(x.get("value") or 0 for x in lots)
        costs = [x.get("cost") for x in lots]
        known = [c for c in costs if c]
        pos = {k: v for k, v in first.items() if k not in ("id", "account", "account_id", "folio", "held_in", "cost", "gain", "transactions", "network", "network_name")}
        if kind == "crypto":
            pos["networks"] = sorted({x.get("network_name") or "" for x in lots} - {""})
        pos.update(
            {
                "id": f"{ {'mf': 'mf', 'us': 'us', 'crypto': 'cr'}.get(kind, 'eq')}:{key}",
                qty_key: round(sum(x.get(qty_key) or 0 for x in lots), 4),
                "value": round(value, 2),
                "day_change": round(sum(x.get("day_change") or 0 for x in lots), 2),
                **({"value_usd": round(sum(x.get("value_usd") or 0 for x in lots), 4)} if kind == "us" else {}),
                "cost": round(sum(known), 2) if known else None,
                "cost_complete": bool(known) and len(known) == len(lots),
                "held_in": sorted({x.get("held_in") or "demat" for x in lots}),
                "lots": [
                    {
                        "id": x["id"],
                        "account": x.get("account") or ("Mutual fund folio" if x.get("held_in") == "folio" else None),
                        "account_id": x.get("account_id"),
                        "held_in": x.get("held_in") or "demat",
                        "folio": x.get("folio"),
                        qty_key: x.get(qty_key),
                        "price": x.get("price"),
                        "value": x.get("value"),
                        "cost": x.get("cost"),
                        "has_transactions": x.get("has_transactions", False),
                        **({"value_usd": x.get("value_usd"), "price_usd": x.get("price_usd")} if kind == "us" else {}),
                        **({"network": x.get("network_name"), "symbol": x.get("symbol")} if kind == "crypto" else {}),
                    }
                    for x in sorted(lots, key=lambda x: -(x.get("value") or 0))
                ],
            }
        )
        cost_value = sum(x.get("value") or 0 for x in lots if x.get("cost"))
        if known:
            pos["gain"] = round(cost_value - sum(known), 2)
            pos["gain_pct"] = round((cost_value - sum(known)) / sum(known), 4) if sum(known) else None
        out.append(pos)
    return sorted(out, key=lambda x: -x["value"])


# ---------------- what funds cost ----------------
def costs(funds: list[dict], metas: dict[str, dict], direct_twins: dict[str, dict], gaps: dict[str, float] | None = None) -> dict:
    """Yearly fund fees in rupees (value x expense ratio), and what moving Regular plans to Direct would save.

    Kuvera only lists Direct plans. For a Regular plan we use its Direct twin's expense ratio plus the gap
    between the two plans' actual 1-year returns (that gap is the extra expense ratio), and mark it estimated."""
    rows, yearly, covered = [], 0.0, 0.0
    gaps = gaps or {}
    for f in funds:
        m = metas.get(f.get("isin") or "")
        er = (m or {}).get("expense_ratio")
        estimated = False
        twin = direct_twins.get(f.get("isin") or "")
        if er is None and f.get("plan") == "regular" and twin and twin.get("expense_ratio") is not None and gaps.get(f.get("isin") or "") is not None:
            er = twin["expense_ratio"] + gaps[f["isin"]]
            estimated = True
        if er is None:
            continue
        fee = f["value"] * er
        yearly += fee
        covered += f["value"]
        row = {"id": f["id"], "isin": f.get("isin"), "name": f["name"], "plan": f.get("plan"), "value": f["value"], "expense_ratio": round(er, 5), "yearly": round(fee), "estimated": estimated}
        if f.get("plan") == "regular" and twin and twin.get("expense_ratio") is not None and twin["expense_ratio"] < er:
            row["direct_expense_ratio"] = twin["expense_ratio"]
            row["direct_name"] = twin.get("name")
            row["saving"] = round(f["value"] * (er - twin["expense_ratio"]))
        rows.append(row)
    total_funds = sum(f["value"] for f in funds)
    return {
        "yearly": round(yearly),
        "weighted_expense_ratio": round(yearly / covered, 5) if covered else None,
        "coverage": round(covered / total_funds, 4) if total_funds else None,
        "switch_saving": sum(r.get("saving", 0) for r in rows),
        "ten_year_cost": round(yearly * 10),
        "rows": sorted(rows, key=lambda r: -r["yearly"]),
    }
