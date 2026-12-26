"""Finder: answer a few questions, get the credit card or mutual funds that fit you.

Every possible set of answers to both quizzes is worked out ahead of time and stored in `finder_results`
(about 870 card paths and 96 fund paths), so an answer is a single lookup. The stored results carry a
version: card results are redone when the card data changes, fund results whenever fund data is refreshed
(daily, from the scheduled price refresh). A missing or stale result is worked out on the spot and saved.

Fund data lives in `finder_funds`: one row per Direct Growth scheme the finder can recommend, built from
AMFI's scheme list (already in `prices`) and Kuvera's public fund facts (already cached in `fund_meta`).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ASCENDING, ReplaceOne

from . import cardfinder, db, enrich, fundfinder, normalize
from .config import settings
from .deps import current_user
from .quiz import Quiz

log = logging.getLogger("kosh.finder")
router = APIRouter(prefix="/api/finder")

results = db.db.finder_results
funds_col = db.db.finder_funds
QUIZZES: dict[str, Quiz] = {"cards": cardfinder.QUIZ, "funds": fundfinder.QUIZ}
FUNDS_EVERY = timedelta(hours=24)
_lock = asyncio.Lock()


async def ensure_indexes() -> None:
    await results.create_index([("quiz", ASCENDING), ("version", ASCENDING)])
    await funds_col.create_index([("bucket", ASCENDING)])


# ---------------- fund data ----------------
async def candidates() -> list[dict]:
    """Every Direct Growth scheme in a finder category, one row per scheme."""
    out, seen = [], set()
    cursor = db.prices.find({"kind": "mf", "plan": "direct", "option": "growth"}, {"name": 1, "category": 1, "amc": 1, "scheme_code": 1})
    async for p in cursor:
        if p.get("scheme_code") in seen:
            continue
        b = fundfinder.bucket_of(p.get("category", ""), p.get("name", ""))
        if b:
            seen.add(p.get("scheme_code"))
            out.append({"_id": p["_id"], "name": p["name"], "amc": p.get("amc"), "bucket": b})
    return out


HOUSE_ACRONYMS = {"HDFC", "SBI", "ICICI", "UTI", "DSP", "PPFAS", "HSBC", "IDBI", "LIC", "ITI", "JM", "NJ", "PGIM", "WOC", "IL&FS", "BOI", "ONE", "BNP"}


def house_name(raw: str | None) -> str | None:
    """'AXIS Mutual Fund' -> 'Axis Mutual Fund'; acronyms like HDFC and PPFAS stay as they are."""
    if not raw:
        return None
    words = [w if not (w.isupper() and len(w) > 1) or w in HOUSE_ACRONYMS else w.capitalize() for w in raw.split()]
    return " ".join(words).replace("360 ONE", "360 ONE")


def _years_old(start: str | None, today: date) -> float | None:
    try:
        return (today - date.fromisoformat(start[:10])).days / 365.25 if start else None
    except ValueError:
        return None


def fund_row(c: dict, meta: dict, at: datetime) -> dict:
    r = meta.get("returns") or {}
    age = _years_old(meta.get("start_date"), at.date())

    def ret(key: str, years: int):
        v = r.get(key)
        # Kuvera reports 0 rather than nothing for periods a fund hasn't existed for
        if v is None or v == 0 or (age is not None and age < years):
            return None
        return v

    return {
        "_id": c["_id"],
        "bucket": c["bucket"],
        "name": meta.get("short_name") or enrich.scheme_short(c["name"]) or c["name"],
        "house": house_name(meta.get("fund_name") or c.get("amc")),
        "r1": ret("1y", 1), "r3": ret("3y", 3), "r5": ret("5y", 5),
        "er": meta.get("expense_ratio"), "aum_cr": meta.get("aum_cr"), "vol": meta.get("volatility"),
        "risk": meta.get("risk"), "start": meta.get("start_date"), "at": at,
    }


async def refresh_funds(budget: float = 120) -> dict:
    """Rebuild finder_funds from cached prices and fund facts (fetching missing facts within `budget` seconds)."""
    cands = await candidates()
    if not cands:
        return {"funds": 0, "skipped": "no AMFI data yet"}
    metas = await enrich.fund_meta([c["_id"] for c in cands], budget=budget)
    now = datetime.now(UTC)
    rows = [fund_row(c, metas[c["_id"]], now) for c in cands if c["_id"] in metas]
    if rows:
        await funds_col.bulk_write([ReplaceOne({"_id": r["_id"]}, r, upsert=True) for r in rows], ordered=False)
        await funds_col.delete_many({"at": {"$lt": now}})
    return {"funds": len(rows), "candidates": len(cands)}


async def load_funds() -> list[dict]:
    return [f async for f in funds_col.find({})]


async def funds_version() -> str:
    m = await db.meta.find_one({"_id": "finder"}) or {}
    return m.get("funds_version") or "none"


# ---------------- results for every path ----------------
def _compute(quiz: str, answers: dict[str, str], funds: list[dict] | None) -> dict:
    if quiz == "cards":
        return cardfinder.recommend(answers)
    return fundfinder.recommend(answers, funds or [])


async def _version(quiz: str) -> str:
    return cardfinder.CARD_DATA_VERSION if quiz == "cards" else await funds_version()


async def precompute(quiz: str) -> int:
    """Work out and store the result for every possible set of answers. Returns how many were stored."""
    q = QUIZZES[quiz]
    version = await _version(quiz)
    funds = await load_funds() if quiz == "funds" else None
    now = datetime.now(UTC)
    ops = []
    for answers in q.paths():
        key = Quiz.key(answers)
        ops.append(ReplaceOne({"_id": f"{quiz}:{key}"}, {"_id": f"{quiz}:{key}", "quiz": quiz, "key": key, "answers": answers,
                                                          "result": _compute(quiz, answers, funds), "version": version, "at": now}, upsert=True))
    for i in range(0, len(ops), 500):
        await results.bulk_write(ops[i : i + 500], ordered=False)
    await results.delete_many({"quiz": quiz, "version": {"$ne": version}})
    return len(ops)


async def refresh(force: bool = False) -> dict:
    """Called by the scheduled price refresh. Fund data once a day; results whenever their data changed."""
    async with _lock:
        out: dict = {}
        m = await db.meta.find_one({"_id": "finder"}) or {}
        now = datetime.now(UTC)
        last = m.get("funds_at")
        if settings.fetch_prices and (force or not last or now - last > FUNDS_EVERY):
            try:
                out["funds"] = r = await refresh_funds()
                if r.get("funds"):
                    done = {"funds_version": now.isoformat()}
                    if r["funds"] >= 0.9 * r["candidates"]:  # facts still loading: try again at the next run instead of tomorrow
                        done["funds_at"] = now
                    await db.meta.update_one({"_id": "finder"}, {"$set": done}, upsert=True)
            except Exception as e:  # a source being down must never break the price refresh
                log.warning("finder fund refresh failed: %s", e)
                out["funds"] = f"failed: {e}"
        for quiz in QUIZZES:
            version = await _version(quiz)
            stored = await results.count_documents({"quiz": quiz, "version": version})
            if force or stored < sum(1 for _ in QUIZZES[quiz].paths()):
                out[quiz] = await precompute(quiz)
        return out


# ---------------- routes ----------------
class AnswersIn(BaseModel):
    answers: dict[str, str] = Field(max_length=20)


def _path_count(quiz: str) -> int:
    return sum(1 for _ in QUIZZES[quiz].paths())


@router.get("/{quiz}/questions")
async def questions(quiz: Literal["cards", "funds"], _u: dict = Depends(current_user)):
    out = {**QUIZZES[quiz].public(), "paths": _path_count(quiz)}
    if quiz == "funds":
        m = await db.meta.find_one({"_id": "finder"}) or {}
        out["data_as_of"] = m.get("funds_at")
        out["funds"] = await funds_col.estimated_document_count()
    else:
        out["cards"] = len(cardfinder.CARDS)
        out["data_as_of"] = cardfinder.CARD_DATA_VERSION[:10]
    return out


async def _held(uid: str) -> set[str]:
    """AMFI scheme bases ('parag parikh flexi cap fund', the same for every plan and option) this person holds."""
    doc = await db.portfolios.find_one({"_id": uid}) or {}
    if doc.get("is_demo"):
        return set()
    isins = [m["isin"] for m in normalize.merged(doc).get("mf", []) if m.get("isin")]
    if not isins:
        return set()
    return {p["base"] async for p in db.prices.find({"_id": {"$in": isins}}, {"base": 1}) if p.get("base")}


async def _bases(isins: list[str]) -> dict[str, str]:
    return {p["_id"]: p["base"] async for p in db.prices.find({"_id": {"$in": isins}}, {"base": 1}) if p.get("base")}


@router.post("/{quiz}")
async def answer(quiz: Literal["cards", "funds"], body: AnswersIn, u: dict = Depends(current_user)):
    q = QUIZZES[quiz]
    answers = q.clean(body.answers)
    if answers is None:
        raise HTTPException(422, "Please answer every question.")
    key = Quiz.key(answers)
    version = await _version(quiz)
    doc = await results.find_one({"_id": f"{quiz}:{key}"})
    if doc and doc.get("version") == version:
        result, at = doc["result"], doc["at"]
    else:
        result, at = _compute(quiz, answers, await load_funds() if quiz == "funds" else None), datetime.now(UTC)
        if quiz == "cards" or result.get("status") == "ok":
            await results.replace_one({"_id": f"{quiz}:{key}"}, {"_id": f"{quiz}:{key}", "quiz": quiz, "key": key, "answers": answers,
                                                                 "result": result, "version": version, "at": at}, upsert=True)
    if quiz == "funds" and result.get("picks"):
        held = await _held(str(u["_id"]))
        bases = await _bases([p["isin"] for p in result["picks"]]) if held else {}
        result = {**result, "picks": [{**p, "held": bases.get(p["isin"]) in held} for p in result["picks"]]}
    return {"quiz": quiz, "key": key, "answers": answers, "result": result, "computed_at": at, "paths": _path_count(quiz)}
