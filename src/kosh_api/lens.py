"""Looking at part of a portfolio: positions per account, what a question is about, and a review of that part.

A holding can sit in several accounts (HDFC Bank in Dhan and in Zerodha), so questions about one account have to
use that account's lots, not the whole holding. `detect_scope` reads which accounts or kinds of holding a question
means, carrying the scope over from earlier in the chat ("I'm only talking about my Dhan account" stays true for
the follow-ups until the user widens it). `review` computes, deterministically, everything a good review of that
part needs (concentration, small positions, sectors, market cap, winners and losers, overlap with funds), so
the model only has to explain figures, never derive them.

Thresholds in the observations are common rules of thumb, stated as such, never as advice.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .fmt import pct, rupees, short_rupees

if TYPE_CHECKING:
    from .assistant import Holding


@dataclass
class Position:
    """One holding inside one account (its lots there added up)."""
    holding: Holding
    account: str
    value: float
    cost: float | None  # None when any lot here has no cost
    qty: float | None

    @property
    def gain(self) -> float | None:
        return self.value - self.cost if self.cost else None

    @property
    def gain_pct(self) -> float | None:
        return (self.value - self.cost) / self.cost if self.cost else None


@dataclass
class Account:
    label: str
    kind: str  # demat | folios | us | crypto | nps | other
    value: float = 0.0
    positions: int = 0
    types: dict[str, int] = field(default_factory=dict)
    words: set[str] = field(default_factory=set)


def positions_of(holdings: list[Holding]) -> list[Position]:
    out: list[Position] = []
    for h in holdings:
        by_acct: dict[str, list] = defaultdict(list)
        for lot in h.lots:
            by_acct[lot["account"]].append(lot)
        for acct, lots in by_acct.items():
            value = sum(lot["value"] for lot in lots)
            costs = [lot.get("cost") for lot in lots]
            cost = sum(costs) if costs and all(c for c in costs) else None
            qtys = [lot.get("qty") for lot in lots if lot.get("qty") is not None]
            out.append(Position(h, acct, value, cost, sum(qtys) if qtys else None))
    return out


# words that say nothing about which account is meant
GENERIC = set("account accounts demat broker brokers mutual fund funds folio folios sample app wallet wallets securities "
              "private limited ltd pvt broking services capital stock stocks india the and of my us nps crypto".split())
ALIASES = {"raise": ["dhan"], "zerodha": ["kite", "coin"], "angel": ["angelone"], "icici": ["icicidirect"], "hdfc": ["hdfcsec"],
           "groww": ["grow"], "upstox": ["rksv"], "indmoney": ["ind"], "metamask": ["metamask"]}


def accounts_of(positions: list[Position], summary_accounts: list[dict]) -> list[Account]:
    kinds = {a.get("label"): a.get("kind") for a in summary_accounts or []}
    accts: dict[str, Account] = {}
    for p in positions:
        a = accts.get(p.account)
        if a is None:
            t = p.holding.type
            kind = kinds.get(p.account) or {"mf": "folios", "us": "us", "crypto": "crypto", "nps": "nps"}.get(t, "demat")
            a = accts[p.account] = Account(p.account, "folios" if kind == "mf" else kind)
            words = {w for w in re.findall(r"[a-z0-9]+", p.account.lower()) if w not in GENERIC and (len(w) >= 3 or w.isdigit())}
            for w in list(words):
                words.update(ALIASES.get(w, []))
            a.words = words
        a.value += p.value
        a.positions += 1
        a.types[p.holding.type] = a.types.get(p.holding.type, 0) + 1
    return sorted(accts.values(), key=lambda a: -a.value)


# ---------------- scope ----------------
@dataclass
class Scope:
    accounts: list[str] = field(default_factory=list)  # account labels; empty = every account
    types: list[str] = field(default_factory=list)  # holding types; empty = every type
    carried: bool = False  # true when it came from an earlier question

    @property
    def empty(self) -> bool:
        return not self.accounts and not self.types

    def matches(self, p: Position) -> bool:
        return (not self.accounts or p.account in self.accounts) and (not self.types or p.holding.type in self.types)

    def label(self) -> str:
        kinds = {"stock": "stocks", "etf": "ETFs", "mf": "mutual funds", "us": "US stocks", "crypto": "crypto", "bond": "bonds", "nps": "NPS"}
        t = ", ".join(dict.fromkeys(kinds.get(x, x) for x in self.types if not (x in ("etf", "bond") and "stock" in self.types)))
        a = " and ".join(self.accounts)
        return f"{a} ({t})" if a and t else a or t or "Whole portfolio"


TYPE_WORDS = [  # checked in order; the first phrases win over the generic ones after them
    (r"\b(us|u\.s\.|american|nasdaq|nyse|foreign|international)\s+(stocks?|shares?|equit\w*|portfolio|holdings?)\b", ["us"]),
    (r"\b(crypto\w*|bitcoin|btc|ethereum|eth|coins?|wallets?)\b", ["crypto"]),
    (r"\b(etfs?)\b", ["etf"]),
    (r"\b(mutual\s+funds?|mfs?|sips?|my\s+funds|(?<!emergency\s)(?<!index\s)funds)\b", ["mf"]),
    (r"\b(stocks?|shares?|equities|demat)\b", ["stock", "etf", "bond"]),
]
WIDEN = re.compile(r"\b(whole|entire|overall|total|combined|every\s*thing|all\s+(my\s+)?(investments|accounts|holdings|money|portfolio)|across\s+(all|accounts)|full\s+portfolio)\b", re.I)


def _scope_in(text: str, accounts: list[Account]) -> tuple[Scope | None, bool]:
    """(scope named in this text or None, whether the text widens back to everything)."""
    low = text.lower()
    words = set(re.findall(r"[a-z0-9]+", low))
    hit = [a.label for a in accounts if a.words & words]
    types: list[str] = []
    for rx, ts in TYPE_WORDS:
        if re.search(rx, low):
            types = ts
            break
    if hit:
        # "my Dhan stocks": everything in that demat account; only a different kind ("funds in Dhan") narrows it
        kinds = {t for a in accounts if a.label in hit for t in a.types}
        types = [t for t in types if t in kinds] if types and types != ["stock", "etf", "bond"] else []
    if hit or types:
        return Scope(accounts=hit, types=types), False
    return None, bool(WIDEN.search(low))


def match_accounts(name: str, accounts: list[Account]) -> list[str]:
    """Account labels a name like 'Dhan', 'zerodha 4821' or a full label refers to."""
    low = (name or "").lower().strip()
    exact = [a.label for a in accounts if a.label.lower() == low]
    if exact:
        return exact
    words = set(re.findall(r"[a-z0-9]+", low))
    return [a.label for a in accounts if a.words & words]


def detect_scope(question: str, history: list[dict], accounts: list[Account]) -> Scope:
    scope, widen = _scope_in(question, accounts)
    if scope:
        return scope
    if widen:
        return Scope()
    for turn in reversed(history[-8:]):  # carry the latest scope the user set, unless they widened it since
        if turn.get("role") != "user":
            continue
        s, w = _scope_in(turn.get("content") or "", accounts)
        if s:
            s.carried = True
            return s
        if w:
            break
    return Scope()


# ---------------- review ----------------
def review(positions: list[Position], scope: Scope, whole_total: float, exposure: dict | None = None) -> dict:
    """Everything a review of these positions needs, computed exactly. Merges a holding's lots within the scope."""
    merged: dict[str, dict] = {}
    for p in positions:
        h = p.holding
        m = merged.setdefault(h.id, {"h": h, "value": 0.0, "cost": 0.0, "cost_ok": True, "accounts": set()})
        m["value"] += p.value
        m["accounts"].add(p.account)
        if p.cost:
            m["cost"] += p.cost
        else:
            m["cost_ok"] = False
    rows = sorted((m for m in merged.values() if m["value"] > 0), key=lambda m: -m["value"])
    total = sum(m["value"] for m in rows)
    out: dict = {"scope": scope.label(), "positions": len(rows), "value": total,
                 "share_of_portfolio": total / whole_total if whole_total else None}
    if not rows or total <= 0:
        return out
    for m in rows:
        m["w"] = m["value"] / total
        m["gain"] = m["value"] - m["cost"] if m["cost_ok"] and m["cost"] else None
        m["gain_pct"] = m["gain"] / m["cost"] if m["gain"] is not None else None
    w = [m["w"] for m in rows]
    hhi = sum(x * x for x in w)
    out.update({
        "largest": (rows[0]["h"].name, rows[0]["w"]),
        "top5_share": sum(w[:5]),
        "top10_share": sum(w[:10]) if len(rows) > 10 else None,
        "hhi": hhi,
        "effective_n": 1 / hhi if hhi else None,
        "day_change": sum(m["h"].today * (m["value"] / m["h"].value) for m in rows if m["h"].today and m["h"].value),
    })
    tiny = [m for m in rows if m["w"] < 0.01]
    out["tiny"] = {"count": len(tiny), "share": sum(m["w"] for m in tiny), "names": [m["h"].name for m in tiny[:10]]}
    costed = [m for m in rows if m["gain"] is not None]
    if costed:
        inv = sum(m["cost"] for m in costed)
        now = sum(m["value"] for m in costed)
        out["cost"] = {"known_for": len(costed), "coverage": now / total, "invested": inv, "now": now, "gain": now - inv, "gain_pct": (now - inv) / inv if inv else None}
        losers = sorted((m for m in costed if m["gain"] < 0), key=lambda m: m["gain_pct"])
        winners = sorted((m for m in costed if m["gain"] > 0), key=lambda m: -m["gain_pct"])
        lost_cost = sum(m["cost"] for m in losers)
        out["losing"] = {"count": len(losers), "total": sum(m["gain"] for m in losers), "cost": lost_cost,
                         "pct_of_their_cost": sum(m["gain"] for m in losers) / lost_cost if lost_cost else None,
                         "worst": [(m["h"].name, m["gain"], m["gain_pct"]) for m in losers[:4]]}
        out["best"] = [(m["h"].name, m["gain"], m["gain_pct"]) for m in winners[:3]]
    stocks = [m for m in rows if m["h"].type in ("stock", "etf")]
    if stocks:
        sec: dict[str, float] = defaultdict(float)
        cap: dict[str, float] = defaultdict(float)
        for m in stocks:
            sec[m["h"].sector or ("ETF" if m["h"].type == "etf" else "Unclassified")] += m["value"]
            cap[(m["h"].cap or ("etf" if m["h"].type == "etf" else "unclassified")).lower()] += m["value"]
        st = sum(m["value"] for m in stocks)
        out["sectors"] = sorted(((k, v / st) for k, v in sec.items()), key=lambda kv: -kv[1])
        out["market_cap"] = sorted(((k, v / st) for k, v in cap.items()), key=lambda kv: -kv[1])
        out["sector_basis"] = st
    companies = {c.get("isin"): c for c in (exposure or {}).get("companies") or [] if c.get("isin")}
    also = []
    for m in stocks:
        c = companies.get(m["h"].id.split(":")[-1]) if m["h"].id.startswith("eq:") else None
        if c and c.get("via_funds"):
            also.append((m["h"].name, c["via_funds"], len(c.get("funds") or [])))
    if also:
        out["via_funds"] = sorted(also, key=lambda t: -t[1])[:6]
    out["rows"] = rows
    out["observations"] = _observations(out)
    return out


def _observations(r: dict) -> list[str]:
    """Plain facts measured against common rules of thumb, for the model to weigh, not verdicts."""
    obs = []
    name, top = r["largest"]
    n = r["positions"]
    if n >= 3 and top > 0.10:
        obs.append(f"The largest position, {name}, is {pct(top)} of this part; a common rule of thumb keeps any one stock under about 10%.")
    if n > 5 and r["top5_share"] > 0.6:
        obs.append(f"The top 5 positions are {pct(r['top5_share'])} of this part, so results ride mostly on them.")
    if r.get("effective_n") and n >= 8:
        obs.append(f"Weighted by size it behaves like about {r['effective_n']:.1f} equal positions out of {n} (effective number, 1/HHI).")
    t = r["tiny"]
    if t["count"] >= 3:
        obs.append(f"{t['count']} positions are under 1% each (together {pct(t['share'])}); positions that small barely move results, so they add tracking work more than diversification.")
    if n > 30:
        obs.append(f"{n} positions is more than most people can follow closely; past roughly 20 to 30 stocks, extra names add little diversification.")
    if n <= 5 and r.get("value"):
        obs.append(f"Only {n} positions, so one company's bad news moves this part a lot.")
    for s, share in r.get("sectors", [])[:1]:
        if share > 0.30 and s not in ("Unclassified", "ETF"):
            obs.append(f"{s} is {pct(share)} of the shares here; above about 25 to 30% in one sector, a sector slump hurts noticeably.")
    unc = dict(r.get("sectors", [])).get("Unclassified", 0)
    if unc > 0.2:
        obs.append(f"Kosh has no sector for {pct(unc)} of these shares, so sector figures are partial.")
    c = r.get("cost")
    if c and c["coverage"] < 0.9:
        obs.append(f"Purchase cost is known for {c['known_for']} of {n} positions ({pct(c['coverage'])} of value); gains cover only those.")
    elif not c:
        obs.append("No purchase costs are on these statements, so gains can't be worked out.")
    lo = r.get("losing")
    if lo and lo["count"]:
        obs.append(f"{lo['count']} positions are below cost, together {rupees(lo['total'], True)}.")
    if r.get("via_funds"):
        names = ", ".join(x[0] for x in r["via_funds"][:3])
        obs.append(f"Some of these companies are also owned through your mutual funds ({names}), so real exposure is higher than the direct holding.")
    return obs


def render_review(r: dict, max_rows: int = 40) -> str:
    """The review as compact text for the model."""
    if not r.get("positions"):
        return f"SCOPE: {r['scope']}: no holdings found here."
    L = [f"SCOPE REVIEW: {r['scope']}: {r['positions']} holdings worth {rupees(r['value'])} ({short_rupees(r['value'])}), "
         f"{pct(r['share_of_portfolio'])} of the whole portfolio. Latest day's change {rupees(r.get('day_change'), True)}."]
    c = r.get("cost")
    if c:
        L.append(f"Cost known for {c['known_for']} of {r['positions']} holdings ({pct(c['coverage'])} of value): invested {rupees(c['invested'])}, "
                 f"now {rupees(c['now'])}, gain {rupees(c['gain'], True)} ({pct(c['gain_pct'], 1, True)}).")
    name, top = r["largest"]
    conc = f"Concentration: largest {name} {pct(top)}" + (f"; top 5 together {pct(r['top5_share'])}" if r["positions"] > 5 else "")
    if r.get("top10_share"):
        conc += f"; top 10 {pct(r['top10_share'])}"
    if r.get("effective_n"):
        conc += f"; effective number of holdings {r['effective_n']:.1f} (HHI {r['hhi']:.3f})"
    L.append(conc + ".")
    t = r["tiny"]
    if t["count"]:
        L.append(f"Under 1% each: {t['count']} holdings, together {pct(t['share'])}: {', '.join(t['names'])}{' and more' if t['count'] > len(t['names']) else ''}.")
    lo = r.get("losing")
    if lo is not None:
        if lo["count"]:
            L.append(f"Below cost: {lo['count']}, together {rupees(lo['total'], True)} on {rupees(lo['cost'])} invested in them ({pct(lo['pct_of_their_cost'], 1, True)}), "
                     f"which is {pct(lo['total'] / r['value'], 1, True)} of this scope's value. Worst: " + "; ".join(f"{n} {rupees(g, True)} ({pct(p, 1, True)})" for n, g, p in lo["worst"]) + ".")
        else:
            L.append("Below cost: none of the holdings with a known cost.")
    if r.get("best"):
        L.append("Best: " + "; ".join(f"{n} {rupees(g, True)} ({pct(p, 1, True)})" for n, g, p in r["best"]) + ".")
    if r.get("sectors"):
        L.append(f"Sectors of the shares here ({rupees(r['sector_basis'])}): " + "; ".join(f"{s} {pct(v)} ({rupees(v * r['sector_basis'])})" for s, v in r["sectors"][:8]) + ".")
        L.append("Market cap: " + "; ".join(f"{k.title()} {pct(v)}" for k, v in r["market_cap"]) + ".")
    if r.get("via_funds"):
        L.append("Also owned through mutual funds: " + "; ".join(f"{n} {rupees(v)} via {k} fund{'s' if k != 1 else ''}" for n, v, k in r["via_funds"]) + ".")
    if r.get("observations"):
        L.append("Observations (rules of thumb, not advice):")
        L += [f"- {o}" for o in r["observations"]]
    L.append(f"HOLDINGS IN SCOPE (name | value | % of scope | gain on cost | sector | cap{' | accounts' if any(len(m['accounts']) > 1 for m in r['rows']) else ''}):")
    for m in r["rows"][:max_rows]:
        h = m["h"]
        g = f"{pct(m['gain_pct'], 1, True)}" if m["gain_pct"] is not None else "no cost"
        extra = [h.sector or ("ETF" if h.type == "etf" else h.type_label), (h.cap or "").title() or "-"]
        if len(m["accounts"]) > 1:
            extra.append(" + ".join(sorted(m["accounts"])))
        L.append(f"- {h.name} | {rupees(m['value'])} | {pct(m['w'])} | {g} | {' | '.join(extra)}")
    if len(r["rows"]) > max_rows:
        rest = r["rows"][max_rows:]
        L.append(f"- … and {len(rest)} more worth {rupees(sum(m['value'] for m in rest))}")
    return "\n".join(L)


def review_json(r: dict, max_rows: int = 25) -> dict:
    """The review as a tool result (same numbers as render_review)."""
    if not r.get("positions"):
        return {"scope": r["scope"], "holdings": 0}
    out = {"scope": r["scope"], "holdings": r["positions"], "value": rupees(r["value"]), "share_of_whole_portfolio": pct(r["share_of_portfolio"]),
           "largest": {"name": r["largest"][0], "share_of_scope": pct(r["largest"][1])}, "top5_share_of_scope": pct(r["top5_share"]),
           "effective_number_of_holdings": round(r["effective_n"], 1) if r.get("effective_n") else None,
           "under_1pct": {"count": r["tiny"]["count"], "together": pct(r["tiny"]["share"])}}
    if r.get("cost"):
        c = r["cost"]
        out["cost"] = {"known_for": c["known_for"], "coverage_of_value": pct(c["coverage"]), "invested": rupees(c["invested"]), "gain": rupees(c["gain"], True), "gain_pct": pct(c["gain_pct"], 1, True)}
    if r.get("losing"):
        out["below_cost"] = {"count": r["losing"]["count"], "together": rupees(r["losing"]["total"], True)}
    if r.get("sectors"):
        out["sectors_of_shares"] = {s: pct(v) for s, v in r["sectors"][:8]}
        out["market_cap_of_shares"] = {k: pct(v) for k, v in r["market_cap"]}
    out["observations"] = r.get("observations", [])
    out["holdings_list"] = [{"name": m["h"].name, "value": rupees(m["value"]), "share_of_scope": pct(m["w"]),
                             "gain": f"{rupees(m['gain'], True)} ({pct(m['gain_pct'], 1, True)})" if m["gain"] is not None else "no cost",
                             **({"sector": m["h"].sector} if m["h"].sector else {})} for m in r["rows"][:max_rows]]
    if len(r["rows"]) > max_rows:
        out["more"] = f"{len(r['rows']) - max_rows} more not listed"
    return out
