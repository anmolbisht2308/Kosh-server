"""Combine every uploaded account into one portfolio, counting each holding once.

Each upload is one account: a demat (stocks, ETFs, bonds, funds held in demat), a mutual fund
platform's folios, or a US stocks account. Uploading the same account again replaces it.

Older portfolios may still carry the CAS uploads Kosh used to read (`rta` and `demat`); they
show up as two accounts until the person removes them.

Counting once:
  - the same folio (fund + folio number) in two uploads is one holding; the copy with
    transactions wins, then the newer upload;
  - fund units held in a demat that a folio upload also lists (same fund, the folio has the
    same units plus a fraction that demat can't hold) are one holding; the folio copy wins
    because it carries the cost.
"""

from __future__ import annotations

OUTFLOW = {"PURCHASE", "PURCHASE_SIP", "SWITCH_IN", "SWITCH_IN_MERGER", "STT_TAX", "STAMP_DUTY_TAX", "TDS_TAX"}
INFLOW = {"REDEMPTION", "SWITCH_OUT", "SWITCH_OUT_MERGER", "DIVIDEND_PAYOUT"}

LEGACY = {"rta": "Mutual funds (earlier CAS upload)", "demat": "Demat (earlier eCAS upload)"}


def cash_flow(txn_type: str, amount: float | None) -> float | None:
    """Money from the investor's point of view: paid in is negative, received is positive."""
    if amount is None or amount == 0:
        return None
    if txn_type in OUTFLOW:
        return -abs(amount)
    if txn_type in INFLOW:
        return abs(amount)
    return None  # reinvested dividends, segregation, gifts, misc: no cash moved


def _counts(h: dict) -> dict:
    return {k: len(h.get(k) or []) for k in ("stocks", "mf", "bonds", "us")}


def uploads(p: dict) -> list[dict]:
    """Every account in the portfolio, newest upload first, each with its holdings."""
    out = [dict(a) for a in p.get("accounts") or []]
    for fam, label in LEGACY.items():
        part = p.get(fam)
        if not part:
            continue
        h = part.get("holdings") or {}
        meta = part.get("meta") or {}
        out.append({
            "id": fam,
            "label": label,
            "broker": meta.get("source"),
            "kind": "mf" if fam == "rta" else "demat",
            "filename": meta.get("filename"),
            "as_of": meta.get("period_to"),
            "uploaded_at": part.get("uploaded_at"),
            "legacy": True,
            "counts": _counts(h),
            "total": round(sum((x.get("value") or 0) for k in ("mf", "stocks", "bonds") for x in h.get(k) or []), 2),
            "currency": "INR",
            "history": meta.get("history") or [],
            "holdings": h,
        })
    out.sort(key=lambda a: a.get("uploaded_at") or 0, reverse=True)
    return out


def public(a: dict) -> dict:
    """An account as the web app sees it: everything but the holdings themselves."""
    return {k: v for k, v in a.items() if k not in ("holdings", "key")}


def as_statement(a: dict) -> dict:
    """An account in the shape the previous web app reads (`statements`), so a cached or
    not-yet-redeployed frontend keeps working. Safe to remove once every client reads `uploads`."""
    return {
        "family": a["id"],
        "source": a.get("broker") or "",
        "source_label": a.get("label") or "",
        "detailed": False,
        "period_to": a.get("as_of"),
        "filename": a.get("filename") or "",
        "uploaded_at": a.get("uploaded_at"),
        "counts": a.get("counts") or {},
        "statement_total": a.get("total"),
        "history": a.get("history") or [],
    }


def merged(portfolio: dict) -> dict:
    accs = uploads(portfolio)
    legacy_rta = {m.get("isin") for m in ((portfolio.get("rta") or {}).get("holdings") or {}).get("mf") or []}
    folios: dict[tuple, dict] = {}
    demat_mf: list[dict] = []
    stocks: list[dict] = []
    bonds: list[dict] = []
    us: list[dict] = []
    coins: list[dict] = []
    fds: list[dict] = []
    nps = None
    for a in accs:  # newest first
        h = a.get("holdings") or {}
        for m in h.get("mf") or []:
            if m.get("held_in") == "folio":
                if a["id"] == "demat" and m.get("isin") in legacy_rta:
                    continue  # an eCAS repeats the CAS folios, sometimes with the folio printed differently
                key = (m.get("isin") or m.get("name"), (m.get("folio") or "").split("/")[0].strip())
                cur = folios.get(key)
                if cur is None or (m.get("transactions") and not cur.get("transactions")):
                    folios[key] = m
            else:
                demat_mf.append(m)
        stocks += h.get("stocks") or []
        bonds += h.get("bonds") or []
        us += h.get("us") or []
        coins += h.get("crypto") or []
        fds += h.get("fd") or []
        nps = nps or h.get("nps")

    folio_units: dict[str, list[float]] = {}
    for m in folios.values():
        if m.get("isin"):
            folio_units.setdefault(m["isin"], []).append(m.get("units") or 0.0)
    mf = list(folios.values())
    for m in demat_mf:
        u = m.get("units") or 0.0
        if any(0 <= fu - u < 1 for fu in folio_units.get(m.get("isin") or "", [])):
            continue
        mf.append(m)
    return {"mf": mf, "stocks": stocks, "bonds": bonds, "nps": nps, "us": us, "crypto": coins, "fd": fds}

