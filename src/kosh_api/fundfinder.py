"""Mutual fund finder: four questions about the money, then two funds that suit it.

How funds are picked:
  1. The answers decide what kind of fund fits (goal, how long the money can stay invested, how someone
     reacts to a fall). That gives two fund categories, e.g. flexi cap + mid cap for 10+ years with a strong
     stomach, liquid + overnight for money needed within months.
  2. Within each category we rank every Direct Growth fund on what the person said matters most:
     returns (5-year, else 3-year), cost (expense ratio), steadiness (return per unit of volatility), or a
     big, established fund house (only the largest funds in the category, then by returns).
  3. The second fund always comes from a different fund house than the first.

Data: the scheme list and categories come from AMFI's daily NAV file; returns, expense ratio, fund size and
volatility from Kuvera's public scheme data (both already used by Kosh). They refresh daily in the
background, and every possible set of answers is worked out ahead of time and stored (see finder.py).
Past returns don't promise future returns, and Kosh isn't paid by any fund house.
"""

from __future__ import annotations

import re
from datetime import date

from .fmt import pct, rupees
from .quiz import Option, Question, Quiz

DISCLAIMER = "Mutual fund investments are subject to market risks. Past returns don't promise future returns. This is general information based on your answers, not personal advice. Kosh isn't paid by any fund house."

O = Option
QUIZ = Quiz(
    "funds",
    [
        Question("goal", "What is this money for?", (
            O("wealth", "Building long-term wealth"),
            O("tax", "Saving tax under 80C"),
            O("goal", "A goal a few years away", "A car, a wedding, a house down payment"),
            O("park", "Parking money I may need soon"),
        )),
        Question("horizon_wealth", "When might you need this money?", (
            O("3_5", "In 3 to 5 years"), O("5_10", "In 5 to 10 years"), O("10_plus", "Not for 10 years or more"),
        ), when={"goal": ("wealth",)}),
        Question("horizon_goal", "When is the goal?", (
            O("1_3", "In 1 to 3 years"), O("3_5", "In 3 to 5 years"), O("5_plus", "More than 5 years away"),
        ), when={"goal": ("goal",)}),
        Question("horizon_park", "When might you need it back?", (
            O("u6m", "Within 6 months"), O("6_12m", "In 6 to 12 months"), O("1_3y", "In 1 to 3 years"),
        ), when={"goal": ("park",)}),
        Question("drop", "Say ₹1,00,000 you invested falls to ₹75,000 in a bad month. What do you do?", (
            O("more", "Invest more, it's on sale"), O("hold", "Hold and wait it out"), O("sell", "Sell, I can't watch that"),
        ), when={"goal": ("wealth", "tax", "goal")}),
        Question("priority", "What matters most to you in a fund?", (
            O("returns", "The highest returns"),
            O("cost", "The lowest fees"),
            O("steady", "Steady, with fewer surprises"),
            O("big", "A big, trusted fund house"),
        )),
    ],
)

# ---------------- fund categories ----------------
EQUITY, HYBRID, DEBT = "equity", "hybrid", "debt"
BUCKETS: dict[str, dict] = {
    "flexi_cap": dict(label="Flexi cap", kind=EQUITY, cat=r"flexi ?cap", about="invests across large, mid and small companies as the manager sees fit"),
    "large_cap": dict(label="Large cap", kind=EQUITY, cat=r"large ?cap fund", not_cat=r"large\s*(&|and)\s*mid", about="invests in India's 100 biggest companies"),
    "large_mid": dict(label="Large & mid cap", kind=EQUITY, cat=r"large\s*(&|and)\s*mid", about="splits between big and mid-sized companies"),
    "mid_cap": dict(label="Mid cap", kind=EQUITY, cat=r"\bmid ?cap fund", not_cat=r"large", about="invests in mid-sized companies, for faster growth and bigger falls"),
    "small_cap": dict(label="Small cap", kind=EQUITY, cat=r"small ?cap fund", about="invests in small companies, with the most growth potential and the deepest falls"),
    "elss": dict(label="ELSS tax saver", kind=EQUITY, cat=r"\belss\b", index_name=r"elss|tax saver", about="is an equity fund with a 3-year lock-in that counts for 80C"),
    "index_n50": dict(label="Nifty 50 index", kind=EQUITY, index_name=r"nifty 50 index|sensex index", not_name=r"next|equal|value|momentum|quality|alpha|low vol|elss|tax|shariah|50:50|arbitrage",
                      about="copies the Nifty 50 at a very low cost"),
    "index_n500": dict(label="Nifty 500 index", kind=EQUITY, index_name=r"nifty 500 index|total market index", not_name=r"momentum|value|quality|equal|multicap 50|shariah",
                       about="copies the 500 biggest Indian companies at a very low cost"),
    "index_mid150": dict(label="Midcap 150 index", kind=EQUITY, index_name=r"midcap 150 index", not_name=r"momentum|quality|value|alpha",
                         about="copies the Nifty Midcap 150 at a low cost"),
    "aggressive_hybrid": dict(label="Aggressive hybrid", kind=HYBRID, cat=r"aggressive hybrid", about="keeps 65-80% in shares and the rest in bonds"),
    "baf": dict(label="Balanced advantage", kind=HYBRID, cat=r"balanced advantage|dynamic asset", about="moves between shares and bonds as markets get cheap or expensive"),
    "multi_asset": dict(label="Multi asset", kind=HYBRID, cat=r"multi asset", about="holds shares, bonds and gold together"),
    "equity_savings": dict(label="Equity savings", kind=HYBRID, cat=r"equity savings", about="puts about a third each in shares, hedged shares and bonds, for mild ups and downs"),
    "conservative_hybrid": dict(label="Conservative hybrid", kind=HYBRID, cat=r"conservative hybrid", about="keeps mostly bonds with a little in shares"),
    "arbitrage": dict(label="Arbitrage", kind=DEBT, cat=r"arbitrage", about="earns the price gap between cash and futures markets, with low risk and equity-style tax"),
    "liquid": dict(label="Liquid", kind=DEBT, cat=r"liquid fund", about="lends for up to 91 days, and pays you back in a day"),
    "overnight": dict(label="Overnight", kind=DEBT, cat=r"overnight fund", about="lends for one day at a time, the lowest risk there is"),
    "money_market": dict(label="Money market", kind=DEBT, cat=r"money market", about="lends for up to a year to banks and big companies"),
    "ultra_short": dict(label="Ultra short duration", kind=DEBT, cat=r"ultra short (term|duration)", not_cat=r"to short", about="lends for 3 to 6 months"),
    "short_duration": dict(label="Short duration", kind=DEBT, cat=r"short (term|duration) fund", not_cat=r"ultra", about="lends for 1 to 3 years"),
    "corporate_bond": dict(label="Corporate bond", kind=DEBT, cat=r"corporate bond", about="lends to top-rated companies"),
    "banking_psu": dict(label="Banking & PSU", kind=DEBT, cat=r"banking (and|&) psu", about="lends to banks and government companies"),
}
EXCLUDE_NAME = re.compile(r"\b(series|fixed maturity|fmp|interval|etf|fund of funds?|fof|segregated|unclaimed)\b", re.I)

# when cost matters most, an active category is swapped for the index fund that does the same job
CHEAP_SWAP = {"large_cap": "index_n50", "flexi_cap": "index_n500", "large_mid": "index_n500", "mid_cap": "index_mid150"}
FALLBACK = {"index_n50": "large_cap", "index_n500": "flexi_cap", "index_mid150": "mid_cap", "banking_psu": "corporate_bond",
            "corporate_bond": "short_duration", "ultra_short": "money_market", "equity_savings": "conservative_hybrid"}

PLAN: dict[tuple, tuple[str, str]] = {
    ("wealth", "3_5", "more"): ("flexi_cap", "aggressive_hybrid"),
    ("wealth", "3_5", "hold"): ("aggressive_hybrid", "baf"),
    ("wealth", "3_5", "sell"): ("baf", "equity_savings"),
    ("wealth", "5_10", "more"): ("large_mid", "flexi_cap"),
    ("wealth", "5_10", "hold"): ("index_n50", "flexi_cap"),
    ("wealth", "5_10", "sell"): ("baf", "multi_asset"),
    ("wealth", "10_plus", "more"): ("flexi_cap", "mid_cap"),
    ("wealth", "10_plus", "hold"): ("flexi_cap", "large_mid"),
    ("wealth", "10_plus", "sell"): ("index_n50", "baf"),
    ("goal", "1_3", "more"): ("arbitrage", "short_duration"),
    ("goal", "1_3", "hold"): ("arbitrage", "short_duration"),
    ("goal", "1_3", "sell"): ("short_duration", "money_market"),
    ("goal", "3_5", "more"): ("aggressive_hybrid", "baf"),
    ("goal", "3_5", "hold"): ("baf", "equity_savings"),
    ("goal", "3_5", "sell"): ("equity_savings", "conservative_hybrid"),
    ("goal", "5_plus", "more"): ("flexi_cap", "aggressive_hybrid"),
    ("goal", "5_plus", "hold"): ("aggressive_hybrid", "baf"),
    ("goal", "5_plus", "sell"): ("baf", "multi_asset"),
    ("park", "u6m"): ("liquid", "overnight"),
    ("park", "6_12m"): ("money_market", "ultra_short"),
    ("park", "1_3y"): ("short_duration", "arbitrage"),
}
MIN_AUM_CR = 100  # tiny funds can close or merge; skip them when there's a choice


def bucket_of(category: str, name: str) -> str | None:
    """Which finder category an AMFI scheme belongs to, if any."""
    c, n = (category or "").lower(), (name or "").lower()
    if EXCLUDE_NAME.search(n):
        return None
    is_index = "index fund" in c
    for key, b in BUCKETS.items():
        if is_index:
            if "index_name" not in b or not re.search(b["index_name"], n) or ("not_name" in b and re.search(b["not_name"], n)):
                continue
            return key
        if "cat" in b and re.search(b["cat"], c) and not ("not_cat" in b and re.search(b["not_cat"], c)):
            return key
    return None


# ---------------- choosing ----------------
def plan_for(a: dict[str, str]) -> tuple[str, str]:
    g = a["goal"]
    if g == "tax":
        return ("elss", "elss")
    if g == "park":
        return PLAN[("park", a["horizon_park"])]
    horizon = a["horizon_wealth"] if g == "wealth" else a["horizon_goal"]
    return PLAN[(g, horizon, a["drop"])]


def _ret(f: dict) -> float | None:
    """The return we compare on: 5-year for equity and hybrid (3-year if younger, slightly marked down), 1-year for debt."""
    if BUCKETS[f["bucket"]]["kind"] == DEBT:
        return f.get("r1") if f.get("r1") is not None else f.get("r3")
    if f.get("r5") is not None:
        return f["r5"]
    return f["r3"] - 0.01 if f.get("r3") is not None else None


def _usable(f: dict) -> bool:
    kind = BUCKETS[f["bucket"]]["kind"]
    if kind == DEBT:
        return f.get("r1") is not None
    return f.get("r3") is not None  # at least 3 years of history for anything with shares in it


def rank(funds: list[dict], priority: str) -> list[dict]:
    pool = [f for f in funds if _usable(f)]
    sized = [f for f in pool if (f.get("aum_cr") or 0) >= MIN_AUM_CR]
    pool = sized or pool
    if not pool:
        return []
    if priority == "cost":
        key = lambda f: (f.get("er") if f.get("er") is not None else 9, -(_ret(f) or -9))  # noqa: E731
    elif priority == "steady":
        def key(f):
            vol = max(f.get("vol") or 0.5, 0.002)
            history = 0 if f.get("r5") is not None or BUCKETS[f["bucket"]]["kind"] == DEBT else 1
            return (history, -((_ret(f) or 0) / vol))
    elif priority == "big":
        sizes = sorted((f.get("aum_cr") or 0 for f in pool), reverse=True)
        cutoff = sizes[min(len(sizes) - 1, max(2, len(sizes) // 3) - 1)]
        pool = [f for f in pool if (f.get("aum_cr") or 0) >= cutoff]
        key = lambda f: -(_ret(f) or -9)  # noqa: E731
    else:
        key = lambda f: -(_ret(f) or -9)  # noqa: E731
    return sorted(pool, key=lambda f: (key(f), f["name"]))


def _bucket_funds(by_bucket: dict[str, list[dict]], bucket: str) -> tuple[str, list[dict]]:
    seen = set()
    while bucket and bucket not in seen:
        seen.add(bucket)
        if any(_usable(f) for f in by_bucket.get(bucket, [])):
            return bucket, by_bucket[bucket]
        bucket = FALLBACK.get(bucket)
    return bucket, []


def _since(start: str | None) -> str | None:
    try:
        return str(date.fromisoformat(start[:10]).year) if start else None
    except ValueError:
        return None


def public_fund(f: dict, priority: str) -> dict:
    b = BUCKETS[f["bucket"]]
    facts = []
    if b["kind"] == DEBT:
        if f.get("r1") is not None:
            facts.append(("1-year return", pct(f["r1"])))
    else:
        if f.get("r5") is not None:
            facts.append(("5-year return", f"{pct(f['r5'])} a year"))
        if f.get("r3") is not None:
            facts.append(("3-year return", f"{pct(f['r3'])} a year"))
    if f.get("er") is not None:
        facts.append(("Expense ratio", pct(f["er"], 2)))
    if f.get("aum_cr"):
        facts.append(("Fund size", f"{rupees(f['aum_cr'])} Cr"))
    why = {
        "returns": "the best long-run returns in its category",
        "cost": "the lowest expense ratio in its category",
        "steady": "the most return for each bit of ups and downs in its category",
        "big": "among the largest funds in its category, with the best returns of those",
    }[priority]
    return {
        "isin": f["_id"], "name": f["name"], "house": f.get("house"), "category": b["label"], "about": b["about"],
        "why": f"Picked for {why}.", "facts": [{"label": k, "value": v} for k, v in facts],
        "risk": f.get("risk"), "since": _since(f.get("start")),
        "r1": f.get("r1"), "r3": f.get("r3"), "r5": f.get("r5"), "er": f.get("er"), "aum_cr": f.get("aum_cr"), "vol": f.get("vol"),
    }


PROFILE = {
    "wealth": "Money for the long run",
    "tax": "Tax saving under 80C",
    "goal": "Money for a goal",
    "park": "Money you may need soon",
}


def _profile(a: dict[str, str], cats: tuple[str, str]) -> str:
    g, d = a["goal"], a.get("drop")
    if g == "park":
        return "You may need this money soon, so it should sit somewhere that barely moves and pays out in a day or two."
    if g == "tax":
        return "ELSS funds are the only mutual funds that count for 80C. Your money is locked in for 3 years."
    calm = {"more": "falls don't scare you", "hold": "you can sit through a fall", "sell": "big falls would worry you"}[d]
    if BUCKETS[cats[0]]["kind"] == DEBT:
        return f"With the money needed within 3 years, shares are too risky even though {calm}, so both picks lend money instead."
    mix = "mostly shares" if BUCKETS[cats[0]]["kind"] == EQUITY else "a mix of shares and bonds"
    return f"Your money has time and {calm}, so {mix} makes sense."


def recommend(a: dict[str, str], funds: list[dict]) -> dict:
    """Two funds for one set of answers. `funds` is every fund the finder knows (see finder.load_funds)."""
    by_bucket: dict[str, list[dict]] = {}
    for f in funds:
        by_bucket.setdefault(f["bucket"], []).append(f)
    cats = plan_for(a)
    notes: list[str] = []
    if a["priority"] == "cost":
        swapped = tuple(CHEAP_SWAP.get(c, c) for c in cats)
        if swapped != cats:
            notes.append("You care most about fees, so we picked index funds where one does the same job for less.")
        cats = swapped  # type: ignore[assignment]
    picks: list[dict] = []
    houses: set[str] = set()
    for i, c in enumerate(cats):
        used_bucket, pool = _bucket_funds(by_bucket, c)
        for f in rank(pool, a["priority"]):
            if f["_id"] in {p["isin"] for p in picks} or (f.get("house") and f["house"] in houses):
                continue
            picks.append({**public_fund(f, a["priority"]), "role": "Top pick" if i == 0 else "Also consider"})
            houses.add(f.get("house") or f["_id"])
            break
    if a["goal"] == "tax":
        notes.append("The 80C deduction applies only under the old tax regime. Under the new regime ELSS saves no tax, but it's still a good equity fund.")
    if a.get("drop") == "sell" and a["goal"] != "park" and any(BUCKETS[c]["kind"] != DEBT for c in cats):
        notes.append("Even these will fall at times. Investing a fixed amount every month (a SIP) makes the falls easier to sit through.")
    if any(BUCKETS[c]["kind"] == DEBT for c in cats) and a["goal"] != "tax":
        notes.append("Gains on debt funds are taxed at your income-tax slab rate. Arbitrage funds are taxed like equity.")
    return {
        "picks": picks,
        "profile": PROFILE[a["goal"]],
        "summary": _profile(a, cats),
        "notes": notes,
        "disclaimer": DISCLAIMER,
        "status": "ok" if picks else "no_data",
    }
