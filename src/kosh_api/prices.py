"""Free, public price sources — no API keys, no cost.

- Mutual funds: AMFI's daily NAV file (official, every scheme, with plan and category).
- Stocks: NSE's daily "bhavcopy" CSV (closing prices for every listed share, keyed by ISIN).
- 1-year NAV history (for the Direct vs Regular comparison): api.mfapi.in, a free open API.

Prices are cached in Mongo and refreshed at most every few hours, so the sources are
hit a handful of times a day no matter how many people use Kosh.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import zipfile
from datetime import UTC, date, datetime, timedelta

import httpx
from pymongo import UpdateOne

from . import db
from .config import settings

log = logging.getLogger("kosh.prices")

AMFI_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
NSE_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d}_F_0000.csv.zip"
MFAPI_URL = "https://api.mfapi.in/mf/{code}"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"
REFRESH_EVERY = timedelta(hours=4)

_lock = asyncio.Lock()


# ---------------- AMFI ----------------
def asset_class(category: str, name: str) -> str:
    c, n = category.lower(), name.lower()
    if "equity scheme" in c or "elss" in c:
        return "equity"
    if "debt scheme" in c:
        return "debt"
    if "hybrid scheme" in c:
        return "hybrid"
    if any(k in n for k in ("gold", "silver")):
        return "gold"
    if any(k in n for k in ("liquid", "gilt", "bond", "debt", "overnight", "money market", "sdl", "g-sec", "crisil ibx", "treasury")):
        return "debt"
    if "solution oriented" in c or "children" in c or "retirement" in c:
        return "hybrid"
    return "equity"  # index funds, ETFs and FoFs are mostly equity


def scheme_base(name: str) -> str:
    """'HDFC Mid Cap Fund - Direct Plan - Growth Option' -> 'hdfc mid cap fund' (same for both plans)."""
    n = name.lower()
    n = re.sub(r"\((?:[^)]*)\)", " ", n)
    n = re.sub(r"\b(direct|regular)\b(\s+plan)?", " ", n)
    n = re.sub(r"\b(growth|idcw|dividend|bonus|payout|reinvest(ment)?|option|plan|monthly|quarterly|annual|half yearly|weekly|daily|cum capital withdrawal|income distribution)\b", " ", n)
    n = re.sub(r"[-–_/]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def option_key(text: str) -> str:
    t = text.lower()
    if "growth" in t:
        return "growth"
    if "bonus" in t:
        return "bonus"
    freq = next((f for f in ("daily", "weekly", "monthly", "quarterly", "half yearly", "annual") if f in t), "")
    kind = "reinvest" if "reinvest" in t else "payout"
    return f"idcw {freq} {kind}".replace("  ", " ").strip()


def parse_amfi(text: str) -> list[dict]:
    rows: list[dict] = []
    category, amc = "", ""
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(";")
        if len(parts) >= 8 and parts[0].isdigit():
            code, isin1, isin2, name, plan, option, nav, nav_date = (p.strip() for p in parts[:8])
            try:
                nav_v = float(nav)
            except ValueError:
                continue
            try:
                d = datetime.strptime(nav_date, "%d-%b-%Y").date().isoformat()
            except ValueError:
                d = None
            plan_text = plan or name  # older rows carry the plan inside the name
            base = dict(
                kind="mf",
                scheme_code=code,
                name=name,
                base=scheme_base(name),
                # some rows leave the plan blank; unknown is better than wrongly calling it Regular
                plan="direct" if "direct" in plan_text.lower() else "regular" if "regular" in plan_text.lower() else None,
                option=option_key(option or name),
                price=nav_v,
                date=d,
                amc=amc,
                category=category,
                asset=asset_class(category, name),
            )
            for isin in (isin1, isin2):
                if re.fullmatch(r"IN[A-Z0-9]{10}", isin or ""):
                    rows.append({**base, "_id": isin})
        elif line.startswith(("Open Ended", "Close Ended", "Interval Fund")):
            m = re.search(r"\((.*)\)", line)
            category = m.group(1) if m else line
        elif len(parts) == 1 and not line.startswith("Scheme Code"):
            amc = line
    return rows


async def _refresh_amfi(client: httpx.AsyncClient) -> int:
    r = await client.get(AMFI_URL)
    r.raise_for_status()
    rows = parse_amfi(r.text)
    if len(rows) < 1000:
        raise RuntimeError(f"AMFI file looked wrong ({len(rows)} rows)")
    old = {d["_id"]: d async for d in db.prices.find({"kind": "mf"}, {"price": 1, "date": 1, "prev_price": 1})}
    ops = []
    for row in rows:
        prev = old.get(row["_id"])
        if prev and prev.get("date") and prev.get("date") != row["date"]:
            row["prev_price"] = prev.get("price")
        elif prev:
            row["prev_price"] = prev.get("prev_price")
        ops.append(UpdateOne({"_id": row["_id"]}, {"$set": row}, upsert=True))
    for i in range(0, len(ops), 2000):
        await db.prices.bulk_write(ops[i : i + 2000], ordered=False)
    return len(rows)


# ---------------- NSE ----------------
def parse_bhavcopy(raw_zip: bytes) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", "ignore")
    out = []
    for r in csv.DictReader(io.StringIO(text)):
        isin = (r.get("ISIN") or "").strip()
        if not isin.startswith("IN") or r.get("FinInstrmTp") != "STK":
            continue
        try:
            close = float(r["ClsPric"])
            prev = float(r.get("PrvsClsgPric") or 0) or None
        except (ValueError, KeyError):
            continue
        out.append({"_id": isin, "kind": "stock", "symbol": r.get("TckrSymb"), "series": r.get("SctySrs"), "name": r.get("FinInstrmNm"), "price": close, "prev_price": prev, "date": r.get("TradDt")})
    # several series can share an ISIN; prefer EQ, then BE
    best: dict[str, dict] = {}
    rank = {"EQ": 0, "BE": 1, "BZ": 2}
    for row in out:
        cur = best.get(row["_id"])
        if cur is None or rank.get(row["series"] or "", 9) < rank.get(cur["series"] or "", 9):
            best[row["_id"]] = row
    return list(best.values())


def _nse_update(row: dict) -> dict:
    """Stocks keep their NSE close as the price. ETFs (INF… ISINs) share their ISIN with the AMFI NAV
    row, so their market close goes in a separate `exchange` field: the two sources must never overwrite
    each other. Units held in demat are worth the market price; units in a folio are worth the NAV."""
    if not row["_id"].startswith("INF"):
        return {"$set": row}
    keep = ("symbol", "series", "price", "prev_price", "date")
    return {"$set": {"exchange": {k: row.get(k) for k in keep}}}


async def _refresh_nse(client: httpx.AsyncClient) -> int:
    today = datetime.now(UTC) + timedelta(hours=5, minutes=30)
    for back in range(0, 7):
        d = (today - timedelta(days=back)).strftime("%Y%m%d")
        r = await client.get(NSE_URL.format(d=d))
        if r.status_code == 200 and r.content[:2] == b"PK":
            rows = parse_bhavcopy(r.content)
            ops = [UpdateOne({"_id": x["_id"]}, _nse_update(x), upsert=True) for x in rows]
            for i in range(0, len(ops), 2000):
                await db.prices.bulk_write(ops[i : i + 2000], ordered=False)
            return len(rows)
    raise RuntimeError("No NSE bhavcopy found for the last 7 days")


COMPANIES_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"


async def _refresh_companies(client: httpx.AsyncClient) -> int:
    """NSE's full company names ('Tata Consultancy Services Limited'); the bhavcopy only has abbreviations."""
    r = await client.get(COMPANIES_URL)
    r.raise_for_status()
    ops = []
    for row in csv.DictReader(io.StringIO(r.text)):
        row = {k.strip(): (v or "").strip() for k, v in row.items() if k}
        isin, name = row.get("ISIN NUMBER"), row.get("NAME OF COMPANY")
        if isin and name and isin.startswith("INE"):
            ops.append(UpdateOne({"_id": isin}, {"$set": {"company": name}}))
    for i in range(0, len(ops), 2000):
        await db.prices.bulk_write(ops[i : i + 2000], ordered=False)
    return len(ops)


async def refresh(force: bool = False) -> dict:
    """Refresh AMFI and NSE prices if they're older than REFRESH_EVERY. Safe to call often."""
    if not settings.fetch_prices:
        return {"skipped": "FETCH_PRICES is off"}
    async with _lock:
        m = await db.meta.find_one({"_id": "prices"}) or {}
        now = datetime.now(UTC)
        result: dict = {}
        async with httpx.AsyncClient(timeout=40, headers={"User-Agent": UA}, follow_redirects=True) as client:
            for key, fn in (("amfi", _refresh_amfi), ("nse", _refresh_nse), ("companies", _refresh_companies)):
                last = m.get(f"{key}_at")
                if not force and last and now - last < REFRESH_EVERY:
                    continue
                try:
                    result[key] = await fn(client)
                    await db.meta.update_one({"_id": "prices"}, {"$set": {f"{key}_at": now, f"{key}_error": None}}, upsert=True)
                except Exception as e:  # a source being down must never break the app
                    log.warning("price refresh %s failed: %s", key, e)
                    result[key] = f"failed: {e}"
                    # back off for an hour before trying again
                    await db.meta.update_one({"_id": "prices"}, {"$set": {f"{key}_at": now - REFRESH_EVERY + timedelta(hours=1), f"{key}_error": str(e)[:200]}}, upsert=True)
        try:  # sector + market-cap reference data: refreshes itself every few weeks
            from . import exposure

            result["reference"] = await exposure.refresh_reference(force=force)
        except Exception as e:
            log.warning("reference refresh failed: %s", e)
        return result


async def latest(isins: list[str]) -> dict[str, dict]:
    if not isins:
        return {}
    return {d["_id"]: d async for d in db.prices.find({"_id": {"$in": list(set(isins))}})}


# ---------------- Direct vs Regular ----------------
def _nav_on_or_before(series: list[dict], target: date) -> float | None:
    for row in series:  # mfapi returns newest first
        try:
            d = datetime.strptime(row["date"], "%d-%m-%Y").date()
        except (KeyError, ValueError):
            continue
        if d <= target:
            return float(row["nav"])
    return None


async def _one_year_return(client: httpx.AsyncClient, code: str) -> float | None:
    r = await client.get(MFAPI_URL.format(code=code))
    if r.status_code != 200:
        return None
    data = r.json().get("data") or []
    if len(data) < 200:
        return None
    try:
        now_nav = float(data[0]["nav"])
        now_d = datetime.strptime(data[0]["date"], "%d-%m-%Y").date()
    except (KeyError, ValueError):
        return None
    then = _nav_on_or_before(data, now_d - timedelta(days=365))
    return (now_nav / then - 1) if then else None


async def plan_gap(regular_isin: str) -> dict | None:
    """How much better the Direct plan of the same scheme did over the last year (as a fraction)."""
    reg = await db.prices.find_one({"_id": regular_isin, "kind": "mf"})
    if not reg or reg.get("plan") != "regular":
        return None
    direct = await db.prices.find_one({"kind": "mf", "base": reg["base"], "option": reg["option"], "plan": "direct"})
    if not direct:
        return None
    key = f"{reg['scheme_code']}:{direct['scheme_code']}"
    today = date.today().isoformat()
    cached = await db.plan_gaps.find_one({"_id": key})
    if cached and cached.get("day") == today:
        return cached.get("gap")
    if not settings.fetch_prices:
        return cached.get("gap") if cached else None
    try:
        async with httpx.AsyncClient(timeout=20, headers={"User-Agent": UA}) as client:
            r_reg, r_dir = await asyncio.gather(_one_year_return(client, reg["scheme_code"]), _one_year_return(client, direct["scheme_code"]))
    except httpx.HTTPError:
        return cached.get("gap") if cached else None
    gap = None
    if r_reg is not None and r_dir is not None:
        gap = {"regular": r_reg, "direct": r_dir, "diff": max(0.0, r_dir - r_reg), "direct_name": direct["name"], "direct_isin": direct["_id"]}
    await db.plan_gaps.update_one({"_id": key}, {"$set": {"gap": gap, "day": today}}, upsert=True)
    return gap


async def direct_isins(regular_isins: list[str]) -> dict[str, str]:
    """Regular-plan ISIN -> the Direct plan ISIN of the same scheme and option (from the AMFI list)."""
    out: dict[str, str] = {}
    regs = [d async for d in db.prices.find({"_id": {"$in": list(set(regular_isins))}, "kind": "mf", "plan": "regular"}, {"base": 1, "option": 1})]
    for reg in regs:
        direct = await db.prices.find_one({"kind": "mf", "base": reg.get("base"), "option": reg.get("option"), "plan": "direct"}, {"_id": 1})
        if direct:
            out[reg["_id"]] = direct["_id"]
    return out


# ---------------- fund name -> ISIN (holdings sheets that list funds by name only) ----------------
_fund_index: tuple[datetime, dict[tuple[str, str | None, str], list[dict]], dict[str, list[dict]]] | None = None
_FILLER = re.compile(r"\b(fund|scheme|the|of|plan|an|open ended|etf fof)\b")


def fund_key(name: str) -> str:
    """'HDFC Flexi Cap Direct Plan Growth' and 'HDFC Flexi Cap Fund' -> 'hdfcflexicap'; 'Mid Cap' == 'Midcap'."""
    b = scheme_base(name).replace("&", " and ")
    b = _FILLER.sub(" ", b)
    return re.sub(r"[^a-z0-9]", "", b)


def _option_of(name: str) -> str:
    t = name.lower()
    if not re.search(r"growth|idcw|dividend|bonus|payout|reinvest", t):
        return "growth"  # platforms often leave it out; growth is by far the most common
    return option_key(name)


async def _funds_by_key() -> tuple[dict[tuple[str, str | None, str], list[dict]], dict[str, list[dict]]]:
    global _fund_index
    now = datetime.now(UTC)
    if _fund_index and now - _fund_index[0] < timedelta(hours=6) and _fund_index[1]:
        return _fund_index[1], _fund_index[2]
    idx: dict[tuple[str, str | None, str], list[dict]] = {}
    by_key: dict[str, list[dict]] = {}
    async for d in db.prices.find({"kind": "mf"}, {"name": 1, "plan": 1, "option": 1, "amc": 1, "price": 1}):
        k = fund_key(d.get("name") or "")
        row = {"isin": d["_id"], "name": d.get("name"), "amc": d.get("amc") or "", "price": d.get("price")}
        idx.setdefault((k, d.get("plan"), d.get("option") or ""), []).append(row)
        by_key.setdefault(k, []).append(row)
    _fund_index = (now, idx, by_key)
    return idx, by_key


def _closest_nav(rows: list[dict], nav: float | None) -> dict | None:
    """AMFI leaves Plan and Option blank for some schemes; the NAV the statement shows tells them apart."""
    if not nav or nav <= 0:
        return None
    priced = [r for r in rows if r.get("price")]
    if not priced:
        return None
    best = min(priced, key=lambda r: abs(r["price"] - nav))
    return best if abs(best["price"] - nav) / nav <= 0.04 else None


async def match_funds(items: list[dict]) -> int:
    """Fill in `isin` on funds that only have a name, from the AMFI list. Returns how many matched."""
    todo = [m for m in items if not m.get("isin") and m.get("name")]
    if not todo:
        return 0
    idx, by_key = await _funds_by_key()
    if not idx:
        return 0
    keys_by_po: dict[tuple[str | None, str], list[str]] = {}
    for k, plan, opt in idx:
        keys_by_po.setdefault((plan, opt), []).append(k)
    import difflib

    hit = 0
    for m in todo:
        name = m["name"]
        key, opt = fund_key(name), _option_of(name)
        plans = ["direct"] if "direct" in name.lower() else ["regular", None]  # platforms drop the word 'Regular'
        found = None
        for plan in plans:
            rows = idx.get((key, plan, opt))
            if not rows:
                near = difflib.get_close_matches(key, keys_by_po.get((plan, opt), []), n=1, cutoff=0.9)
                rows = idx.get((near[0], plan, opt)) if near else None
            if rows:
                amc = (m.get("amc") or "").lower().split(" ")[0]
                found = _closest_nav(rows, m.get("nav")) if len(rows) > 1 else None
                found = found or next((r for r in rows if amc and amc in r["amc"].lower()), rows[0])
                break
        if not found:
            keys = [key] if key in by_key else difflib.get_close_matches(key, list(by_key), n=1, cutoff=0.9)
            found = _closest_nav(by_key.get(keys[0], []) if keys else [], m.get("nav"))
        if found:
            m["isin"] = found["isin"]
            hit += 1
    return hit


async def isins_for_symbols(symbols: list[str]) -> dict[str, str]:
    """NSE symbol -> ISIN, for broker sheets that only print the trading symbol."""
    syms = list({s.upper() for s in symbols if s})
    if not syms:
        return {}
    out = {}
    async for d in db.prices.find({"kind": "stock", "symbol": {"$in": syms}}, {"symbol": 1}):
        out[d["symbol"]] = d["_id"]
    return out


# ---------------- US stocks (free, delayed) ----------------
YAHOO_CHART = ("https://query2.finance.yahoo.com/v8/finance/chart/{sym}?range=5d&interval=1d", "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5d&interval=1d")
FX_URL = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=INR"
US_EVERY = timedelta(hours=4)


async def usd_inr() -> float | None:
    """Rupees per dollar: the ECB reference rate (via frankfurter.dev, free), cached for a few hours."""
    m = await db.meta.find_one({"_id": "fx"}) or {}
    now = datetime.now(UTC)
    if m.get("usd_inr") and m.get("at") and now - m["at"] < US_EVERY:
        return m["usd_inr"]
    if settings.fetch_prices:
        try:
            async with httpx.AsyncClient(timeout=6, headers={"User-Agent": UA}) as client:
                r = await client.get(FX_URL)
                rate = float(r.json()["rates"]["INR"])
                await db.meta.update_one({"_id": "fx"}, {"$set": {"usd_inr": rate, "at": now, "date": r.json().get("date")}}, upsert=True)
                return rate
        except Exception as e:
            log.info("fx failed: %s", type(e).__name__)
    return m.get("usd_inr")


_TICKER = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")


async def _yahoo(client: httpx.AsyncClient, sym: str) -> dict | None:
    if not _TICKER.match((sym or "").upper()):  # tickers come from uploaded files: only real-looking ones reach the URL
        return None
    for url in YAHOO_CHART:  # one host sometimes answers 429 while the other works
        r = await client.get(url.format(sym=sym.replace(".", "-")))
        if r.status_code == 200:
            break
    else:
        return None
    res = (r.json().get("chart") or {}).get("result") or []
    if not res:
        return None
    meta = res[0].get("meta") or {}
    closes = [c for c in ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or [] if c]
    price = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
    if not price:
        return None
    prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
    ts = meta.get("regularMarketTime")
    day = datetime.fromtimestamp(ts, UTC).date().isoformat() if ts else None
    return {"price": float(price), "prev_price": float(prev) if prev else None, "date": day, "name": meta.get("longName") or meta.get("shortName")}


async def us_quotes(symbols: list[str], budget: float = 6.0) -> dict[str, dict]:
    """Latest US close per ticker. Cached in Mongo; a slow or missing source just means the statement's price is used."""
    syms = sorted({s.upper() for s in symbols if s})
    if not syms:
        return {}
    now = datetime.now(UTC)
    cached = {d["_id"]: d async for d in db.us_prices.find({"_id": {"$in": syms}})}
    stale = [s for s in syms if not cached.get(s) or now - cached[s]["at"] >= US_EVERY]
    if stale and settings.fetch_prices:
        sem = asyncio.Semaphore(6)

        async def one(client: httpx.AsyncClient, s: str):
            async with sem:
                try:
                    q = await _yahoo(client, s)
                except Exception:
                    q = None
                if q:
                    doc = {**q, "at": now}
                    cached[s] = {"_id": s, **doc}
                    await db.us_prices.update_one({"_id": s}, {"$set": doc}, upsert=True)

        try:
            async with httpx.AsyncClient(timeout=8, headers={"User-Agent": "Kosh/1.0"}) as client:  # Yahoo throttles browser-like agents harder
                await asyncio.wait_for(asyncio.gather(*(one(client, s) for s in stale)), timeout=budget)
        except (asyncio.TimeoutError, Exception) as e:
            log.info("us quotes partly failed: %s", type(e).__name__)
    return {s: cached[s] for s in syms if s in cached}
