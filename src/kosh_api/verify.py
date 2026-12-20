"""Checking an answer before the user relies on it.

`ungrounded()` pulls every rupee amount and percentage out of the model's answer and looks for it in what the
model was actually given this turn: the portfolio digest, the scope review, the notes and every tool result
(the same idea as number-set precision in table-to-text evaluation, and "proof-carrying numbers"). A figure
matches if it equals a source figure within its displayed rounding, or is the sum or difference of two source
amounts. Counts, years and dates are left alone. What doesn't match is shown to the user as "couldn't trace",
so a confident wrong number never passes silently.

`disclaimer()` makes the not-an-adviser line deterministic instead of trusting the model to add it.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

DISCLAIMER = "_Kosh isn't a SEBI-registered investment adviser; this is information from your own data, not advice. Check big decisions with one._"

_MONTHS = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_DATES = re.compile(
    rf"\b\d{{4}}-\d{{2}}-\d{{2}}\b|\b\d{{1,2}}\s+{_MONTHS}\.?,?\s*(\d{{4}})?\b|\b{_MONTHS}\.?\s+\d{{1,2}},?\s+\d{{4}}\b|\bFY\s?'?\d{{2,4}}(\s?[-–]\s?\d{{2,4}})?\b",
    re.I,
)
_NUM = re.compile(
    r"(?P<pre>[₹$]|rs\.?\s?|inr\s?)?\s?(?P<sign>[+\-−–‐‑])?\s?(?P<pre2>[₹$])?\s?"
    r"(?P<num>\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s?(?P<unit>%|percent\b|per\s?cent\b|lakhs?\b|L\b|crores?\b|Cr\b|k\b|K\b))?",
    re.I,
)
_APPROX = re.compile(r"(≈|~|about|around|roughly|nearly|approx\w*|almost|over|under|close to|some)\s*$", re.I)
_MULT = {"l": 1e5, "lakh": 1e5, "lakhs": 1e5, "cr": 1e7, "crore": 1e7, "crores": 1e7, "k": 1e3}


@dataclass
class Figure:
    text: str
    value: float  # absolute value, in rupees for amounts, in percent for percentages
    kind: str  # money | pct | plain
    tol: float


def figures(text: str) -> list[Figure]:
    text = _DATES.sub(" ", re.sub(r"[*_`]", "", unicodedata.normalize("NFKC", text)))
    out = []
    for m in _NUM.finditer(text):
        raw = m.group("num")
        try:
            v = abs(float(raw.replace(",", "")))
        except ValueError:
            continue
        unit = (m.group("unit") or "").lower().replace(" ", "")
        cur = bool(m.group("pre") or m.group("pre2"))
        decimals = len(raw.split(".")[1]) if "." in raw else 0
        approx = bool(_APPROX.search(text[max(0, m.start() - 14):m.start()]))
        if unit in ("%", "percent", "percent"):
            kind, tol = "pct", max(0.5 * 10 ** -decimals, 0.051)
        elif unit in _MULT:
            mult = _MULT[unit]
            v *= mult
            kind, tol = "money", 0.5 * 10 ** -decimals * mult
        elif cur or ("," in raw and v >= 1000):
            kind, tol = "money", 0.5 * 10 ** -decimals
        else:
            kind, tol = "plain", 0.0
        if approx:
            tol = max(tol, v * 0.03)
        out.append(Figure(m.group(0).strip(), v, kind, tol))
    return out


def ungrounded(answer: str, sources: list[str], limit: int = 6) -> list[str]:
    """Figures in the answer that can't be traced to the sources."""
    src = [f for s in sources if s for f in figures(s)]
    money = sorted({round(f.value, 2) for f in src if f.kind in ("money", "plain") and f.value >= 1})
    pcts = sorted({round(f.value, 4) for f in src if f.kind in ("pct", "plain")})
    pairs: set[float] | None = None
    bad: list[str] = []
    found = figures(answer)
    # working shown in the answer itself ("33.4% + 35.8% = 69.2%") is fine when its parts are grounded
    own_pct = [f.value for f in found if f.kind == "pct"]
    own_money = [f.value for f in found if f.kind == "money"]
    pcts = sorted(set(pcts) | {round(a + b, 4) for i, a in enumerate(own_pct) for b in own_pct[i + 1:]})
    src_money = money
    money = sorted(set(money) | {round(a + b, 2) for i, a in enumerate(own_money) for b in own_money[i + 1:]})
    for f in found:
        if f.kind == "plain":
            continue
        if f.kind == "pct":
            if f.value == 0 or any(abs(f.value - k) <= max(f.tol, 0.01 * k) for k in pcts):
                continue
        else:
            tol = max(f.tol, 0.002 * f.value, 1.0)
            if any(abs(f.value - k) <= tol for k in money):
                continue
            if pairs is None:
                top = src_money[-400:]
                pairs = {round(a + b, 2) for i, a in enumerate(top) for b in top[i:]} | {round(abs(a - b), 2) for i, a in enumerate(top) for b in top[i + 1:]}
            if any(abs(f.value - k) <= tol for k in pairs):
                continue
        if f.text not in bad:
            bad.append(f.text)
        if len(bad) >= limit:
            break
    return bad


_ADVICE = re.compile(r"\b(consider\w*|could|might|option\w*|suggest\w*|recommend\w*|switch\w*|sell\w*|buy\w*|rebalanc\w*|reduc\w*|trim\w*|add\w*|increas\w*|shift\w*|invest\w*|exit\w*|book\w*)\b", re.I)


def disclaimer(answer: str) -> str | None:
    """The line to append, or None when the answer has no suggestions or already says it."""
    if "SEBI" in answer or not _ADVICE.search(answer):
        return None
    return DISCLAIMER
