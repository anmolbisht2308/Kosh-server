"""Exposure: what the investor really owns, across direct stocks and funds.

Free, official reference data only:
  • AMFI's half-yearly market-cap list (Large / Mid / Small for every listed company, by ISIN)
  • NSE index constituent lists (niftyindices.com): industry by ISIN for ~750 companies
Fund-level look-through into individual stocks needs each AMC's monthly portfolio file (no free consolidated
source exists), so for funds we estimate the market-cap split from SEBI's category rules and say so.
"""

from __future__ import annotations

import csv
import io
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

import httpx
from pymongo import UpdateOne

from .db import db

log = logging.getLogger("kosh.exposure")

UA = {"user-agent": "Kosh/1.0"}  # niftyindices stalls on some browser-like strings; a plain one works
NIFTY_LISTS = [
    "https://www.niftyindices.com/IndexConstituent/ind_niftytotalmarket_list.csv",
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
]
REF_TTL = timedelta(days=20)


def _amfi_cap_urls(today: datetime) -> list[str]:
    """AMFI publishes in early Jan (data to 31 Dec) and early Jul (to 30 Jun), on one of two hosts."""
    out = []
    for year in (today.year, today.year - 1):
        for stamp in (f"31Dec{year}", f"30Jun{year}"):
            for host in ("https://portal.amfiindia.com/spages/", "https://www.amfiindia.com/Themes/Theme1/downloads/"):
                out.append(f"{host}AverageMarketCapitalization{stamp}.xlsx")
    return out


def parse_amfi_caps(xlsx: bytes) -> dict[str, str]:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    out: dict[str, str] = {}
    isin_col = cat_col = None
    for row in ws.iter_rows(values_only=True):
        cells = [str(c).strip() if c is not None else "" for c in row]
        if isin_col is None:
            low = [c.lower() for c in cells]
            if "isin" in low:
                isin_col = low.index("isin")
                cat_col = next((i for i, c in enumerate(low) if c.startswith("categori")), len(low) - 1)
            continue
        if len(cells) <= max(isin_col, cat_col):
            continue
        isin, cat = cells[isin_col], cells[cat_col].lower()
        if re.fullmatch(r"IN[A-Z0-9]{10}", isin):
            out[isin] = "large" if "large" in cat else "mid" if "mid" in cat else "small"
    wb.close()
    return out


def parse_nifty_csv(text: str) -> dict[str, dict]:
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        isin = r.get("ISIN Code")
        if isin:
            out[isin] = {"industry": r.get("Industry"), "symbol": r.get("Symbol"), "company": r.get("Company Name")}
    return out


async def refresh_reference(force: bool = False) -> dict:
    """Refresh the company reference table (cap + industry) every few weeks. Never raises."""
    meta = await db.meta.find_one({"_id": "reference"}) or {}
    now = datetime.now(UTC)
    last = meta.get("at")
    if not force and last and now - last.replace(tzinfo=UTC) < REF_TTL:
        return {"skipped": True}
    result: dict = {}
    async with httpx.AsyncClient(timeout=60, headers=UA, follow_redirects=True) as client:
        caps: dict[str, str] = {}
        for url in _amfi_cap_urls(now):
            try:
                r = await client.get(url)
                if r.status_code == 200 and r.content[:2] == b"PK":
                    caps = parse_amfi_caps(r.content)
                    result["caps_from"] = url.rsplit("/", 1)[-1]
                    break
            except Exception as e:  # keep trying the next candidate
                log.info("cap list %s: %s", url, type(e).__name__)
        industries: dict[str, dict] = {}
        for url in NIFTY_LISTS:
            try:
                r = await client.get(url)
                if r.status_code == 200 and "ISIN" in r.text[:300]:
                    industries = parse_nifty_csv(r.text)
                    break
            except Exception as e:
                log.info("industry list %s: %s", url, type(e).__name__)
    ops = []
    for isin in set(caps) | set(industries):
        doc = {}
        if isin in caps:
            doc["cap"] = caps[isin]
        if isin in industries:
            doc.update({k: v for k, v in industries[isin].items() if v})
        ops.append(UpdateOne({"_id": isin}, {"$set": doc}, upsert=True))
    for i in range(0, len(ops), 2000):
        await db.stock_ref.bulk_write(ops[i : i + 2000], ordered=False)
    result.update(caps=len(caps), industries=len(industries))
    if caps or industries:
        await db.meta.update_one({"_id": "reference"}, {"$set": {"at": now, **result}}, upsert=True)
    return result


# ---------------- fund category → market-cap split (SEBI rules, typical mid-points) ----------------
CATEGORY_CAP: list[tuple[str, tuple[float, float, float]]] = [
    (r"large\s*&\s*mid", (0.50, 0.42, 0.08)),
    (r"large cap|nifty 50|sensex|nifty next 50|bluechip", (0.90, 0.07, 0.03)),
    (r"mid ?cap|midcap", (0.12, 0.73, 0.15)),
    (r"small ?cap|smallcap", (0.05, 0.12, 0.83)),
    (r"multi ?cap", (0.42, 0.29, 0.29)),
    (r"flexi ?cap", (0.62, 0.22, 0.16)),
    (r"focused|value|contra|dividend yield|elss|tax", (0.65, 0.20, 0.15)),
    (r"nifty it|bank|financial|pharma|healthcare|fmcg|consumption|infra|psu|manufactur|thematic|sectoral|momentum|quant", (0.58, 0.24, 0.18)),
]


def fund_cap_split(name: str, category: str | None) -> tuple[float, float, float] | None:
    t = f"{category or ''} {name or ''}".lower()
    for pat, split in CATEGORY_CAP:
        if re.search(pat, t):
            return split
    return None


CAP_LABEL = {"large": "Large cap", "mid": "Mid cap", "small": "Small cap", "other": "Not classified"}


async def compute(funds: list[dict], stocks: list[dict], us: list[dict] | None = None) -> dict:
    """Look-through view for the dashboard. Funds' cap split is an estimate; stocks are exact.

    `us` are shares listed abroad that are held directly (rupee `value` at today's rate). They are
    equity and international, but sit outside India's market-cap list and NSE's industries."""
    us = [x for x in us or [] if (x.get("value") or 0) > 0]
    refs = {d["_id"]: d async for d in db.stock_ref.find({"_id": {"$in": [s["isin"] for s in stocks if s.get("isin")]}})}

    equity_funds = [f for f in funds if f.get("asset") == "equity"]
    intl_funds = [f for f in funds if f.get("asset") == "international"]
    stock_value = sum(s["value"] for s in stocks)
    eq_fund_value = sum(f["value"] for f in equity_funds)
    intl_fund_value = sum(f["value"] for f in intl_funds)
    us_value = sum(x["value"] for x in us)
    intl_value = intl_fund_value + us_value
    equity_value = stock_value + eq_fund_value + intl_value

    # market cap: stocks exact (AMFI list), equity funds estimated from their SEBI category
    cap = defaultdict(float)
    cap_exact = 0.0
    for s in stocks:
        c = (refs.get(s.get("isin") or "") or {}).get("cap") or "other"
        cap[c] += s["value"]
        cap_exact += s["value"]
    unclassified_funds = 0.0
    for f in equity_funds:
        split = fund_cap_split(f.get("name") or "", f.get("category") or (f.get("meta") or {}).get("fund_category"))
        if split:
            for k, w in zip(("large", "mid", "small"), split):
                cap[k] += f["value"] * w
        else:
            cap["other"] += f["value"]
            unclassified_funds += f["value"]
    india_equity = stock_value + eq_fund_value
    market_cap = [
        {"key": k, "label": CAP_LABEL[k], "value": round(cap[k], 2), "share": round(cap[k] / india_equity, 4) if india_equity else 0}
        for k in ("large", "mid", "small", "other")
        if cap[k] > 0.5
    ]

    # sectors: direct stocks only (exact industry from NSE index lists)
    sec = defaultdict(float)
    for s in stocks:
        sec[(refs.get(s.get("isin") or "") or {}).get("industry") or "Other"] += s["value"]
    sectors = sorted(({"name": k, "value": round(v, 2), "share": round(v / stock_value, 4) if stock_value else 0} for k, v in sec.items()), key=lambda r: -r["value"])

    # biggest single exposures: direct stocks (summed across accounts) and each fund as one line
    companies = [
        {"name": s["name"], "isin": s.get("isin"), "symbol": s.get("symbol"), "value": s["value"], "share": round(s["value"] / equity_value, 4) if equity_value else 0, "direct": s["value"], "via_funds": 0.0, "funds": [],
         "sector": (refs.get(s.get("isin") or "") or {}).get("industry"), "cap": (refs.get(s.get("isin") or "") or {}).get("cap")}
        for s in stocks
    ] + [
        {"name": x["name"], "isin": None, "symbol": x.get("symbol"), "value": x["value"], "share": round(x["value"] / equity_value, 4) if equity_value else 0, "direct": x["value"], "via_funds": 0.0, "funds": [],
         "sector": None, "cap": None, "abroad": True}
        for x in us
    ]
    companies.sort(key=lambda c: -c["value"])

    geography = [x for x in (
        {"key": "india", "label": "India", "value": round(india_equity, 2), "share": round(india_equity / equity_value, 4) if equity_value else 0},
        {"key": "international", "label": "International", "value": round(intl_value, 2), "share": round(intl_value / equity_value, 4) if equity_value else 0,
         "parts": [p for p in (
             {"key": "us_stocks", "label": "US stocks you hold", "value": round(us_value, 2), "count": len(us)},
             {"key": "funds", "label": "Funds that invest abroad", "value": round(intl_fund_value, 2), "count": len(intl_funds)},
         ) if p["value"] > 0]},
    ) if x["value"] > 0]

    # funds sharing a category tend to own the same large companies
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for f in equity_funds:
        if f.get("plan") != "etf" and f.get("category"):
            by_cat[f["category"].split(" - ")[-1].strip()].append(f)
    overlap = [{"category": c, "funds": [f["name"] for f in fs], "value": round(sum(f["value"] for f in fs), 2)} for c, fs in by_cat.items() if len(fs) >= 2]
    overlap.sort(key=lambda o: -o["value"])

    notes = [
        "Stocks you hold directly are classified exactly, using AMFI's market-cap list and NSE's industry data.",
        "Each fund's split is estimated from SEBI's rules for its category (a mid cap fund must keep at least 65% in mid caps), not from its latest portfolio.",
    ]
    if unclassified_funds:
        notes.append("Some funds don't fit a single category rule; they're shown as not classified.")
    if us:
        notes.append("US shares you hold directly count as international equity, valued at the last US close and today's dollar rate. India's size bands and NSE industries don't cover them.")
    return {
        "available": equity_value > 0,
        "as_of": None,
        # exact = shares held directly (Indian and US); funds are placed by their category
        "coverage": round((stock_value + us_value) / equity_value, 4) if equity_value else 0,
        "equity_value": round(equity_value, 2),
        "india_equity": round(india_equity, 2),
        "us_value": round(us_value, 2),
        "companies": companies[:25],
        "sectors": sectors,
        "market_cap": market_cap,
        "geography": geography,
        "overlap": overlap,
        "fund_categories": sorted(
            ({"name": c, "value": round(sum(f["value"] for f in fs), 2), "count": len(fs)} for c, fs in by_cat.items()), key=lambda r: -r["value"]
        ),
        "notes": notes,
    }
