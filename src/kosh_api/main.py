"""Kosh API: one view of your stocks, mutual funds and US stocks, from the holdings statements your apps already give you."""

from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from typing import Literal

from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from . import analytics, assistant, crypto, db, deposits, enrich, family, finder, imports, llm, normalize, prices, verify
from .config import settings
from .demo import demo_portfolio
from .deps import current_user
from .security import (
    check_secret,
    client_ip,
    hash_secret,
    login_limiter,
    new_recovery_code,
    normalize_recovery,
    sign_token,
    signup_limiter,
    upload_limiter,
    RateLimiter,
    burn_check,
    email_limiter,
)

log = logging.getLogger("kosh")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,}$", re.I)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await db.ensure_indexes()
    await family.ensure_indexes()
    await finder.ensure_indexes()
    yield


app = FastAPI(title="Kosh API", lifespan=lifespan, docs_url=None if settings.is_prod else "/docs", redoc_url=None)
app.add_middleware(CORSMiddleware, allow_origins=settings.web_origin, allow_methods=["*"], allow_headers=["*"], max_age=3600)
app.include_router(family.router)
app.include_router(finder.router)


@app.middleware("http")
async def upload_size_cap(request: Request, call_next):
    """Refuse an oversized upload before its body is read, and before login is checked (FastAPI parses
    the form first), so nobody can fill the server's memory with uploads it would throw away."""
    if request.url.path == "/api/statements":
        try:
            size = int(request.headers.get("content-length") or 0)
        except ValueError:
            size = 0
        if size > (settings.max_upload_mb + 1) * 1024 * 1024:
            return JSONResponse({"error": f"That file is over {settings.max_upload_mb} MB. Holdings statements are usually well under 1 MB."}, status_code=413)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    res = await call_next(request)
    res.headers["X-Content-Type-Options"] = "nosniff"
    res.headers["Referrer-Policy"] = "no-referrer"
    res.headers["Cache-Control"] = "no-store"  # financial data never sits in a shared cache
    return res


# every error comes back as {"error": "..."} — the web app shows it as is
@app.exception_handler(HTTPException)
async def http_error(_req: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(_req: Request, exc: RequestValidationError):
    first = exc.errors()[0] if exc.errors() else {}
    field = str((first.get("loc") or ["", ""])[-1])
    label = FIELD_LABELS.get(field, "This field")
    limit = (first.get("ctx") or {}).get("max_length") or (first.get("ctx") or {}).get("min_length")
    kind = first.get("type", "")
    if kind == "string_too_long":
        msg = f"{label} is too long (at most {limit} characters)"
    elif kind == "string_too_short":
        msg = f"{label} must be at least {limit} characters"
    elif kind == "missing":
        msg = f"{label} is required"
    else:
        msg = first.get("msg", "Invalid input").removeprefix("Value error, ")
    return JSONResponse({"error": msg}, status_code=400)


FIELD_LABELS = {
    "email": "Email",
    "password": "Password",
    "new_password": "New password",
    "current_password": "Current password",
    "name": "Name",
    "recovery_code": "Recovery code",
    "file": "The file",
    "question": "Your question",
    "relation": "Relation",
    "bank": "Bank",
    "principal": "Amount",
    "rate": "Interest rate",
    "start": "Start date",
    "maturity": "Maturity date",
}


# ---------------- auth ----------------
class SignupIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, max_length=60)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


class RecoverIn(BaseModel):
    email: str = Field(max_length=254)
    recovery_code: str = Field(max_length=40)
    new_password: str = Field(min_length=8, max_length=128)


class WalletIn(BaseModel):
    address: str = Field(min_length=1, max_length=120)
    label: str | None = Field(default=None, max_length=40)
    source: str | None = Field(default=None, max_length=20)  # "metamask" when connected, else pasted


class PasswordIn(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class DeleteIn(BaseModel):
    password: str = Field(max_length=128)


def _email(raw: str) -> str:
    e = raw.strip().lower()
    if not EMAIL_RE.match(e):
        raise HTTPException(400, "Enter a valid email address")
    return e


def _public(u: dict) -> dict:
    return {"id": str(u["_id"]), "email": u["email"], "name": u.get("name")}


@app.post("/api/auth/signup", status_code=201)
async def signup(body: SignupIn, request: Request):
    signup_limiter.check(f"signup:{client_ip(request)}")
    email = _email(body.email)
    code = new_recovery_code()
    doc = {
        "email": email,
        "name": (body.name or "").strip() or None,
        "password_hash": hash_secret(body.password),
        "recovery_hash": hash_secret(code),
        "token_version": 0,
        "created_at": datetime.now(UTC),
    }
    try:
        res = await db.users.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "An account with this email already exists. Log in instead.")
    doc["_id"] = res.inserted_id
    # The recovery code is shown once. It's the only way back in if the password is forgotten.
    return {"token": sign_token(str(res.inserted_id), 0), "user": _public(doc), "recovery_code": code}


@app.post("/api/auth/login")
async def login(body: LoginIn, request: Request):
    email = body.email.strip().lower()
    key = f"login:{client_ip(request)}:{email}"
    login_limiter.guard(key)
    email_limiter.guard(f"login:{email}")
    u = await db.users.find_one({"email": email})
    if not u:
        burn_check(body.password)
    if not u or not check_secret(body.password, u.get("password_hash")):
        login_limiter.hit(key)
        email_limiter.hit(f"login:{email}")
        raise HTTPException(401, "Email or password is wrong")
    return {"token": sign_token(str(u["_id"]), u.get("token_version", 0)), "user": _public(u)}


@app.post("/api/auth/recover")
async def recover(body: RecoverIn, request: Request):
    """Forgot password: the recovery code from sign-up sets a new password and issues a new code."""
    email = body.email.strip().lower()
    key = f"recover:{client_ip(request)}:{email}"
    login_limiter.guard(key)
    email_limiter.guard(f"recover:{email}")
    u = await db.users.find_one({"email": email})
    if not u:
        burn_check(body.recovery_code)
    if not u or not check_secret(normalize_recovery(body.recovery_code), u.get("recovery_hash")):
        login_limiter.hit(key)
        email_limiter.hit(f"recover:{email}")
        raise HTTPException(401, "That email and recovery code don't match")
    code = new_recovery_code()
    v = u.get("token_version", 0) + 1
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"password_hash": hash_secret(body.new_password), "recovery_hash": hash_secret(code), "token_version": v}})
    return {"token": sign_token(str(u["_id"]), v), "user": _public(u), "recovery_code": code}


@app.get("/api/auth/me")
async def me(u: dict = Depends(current_user)):
    return {"user": _public(u)}


@app.post("/api/me/password")
async def change_password(body: PasswordIn, request: Request, u: dict = Depends(current_user)):
    key = f"password:{u['_id']}"
    login_limiter.guard(key)
    if not check_secret(body.current_password, u.get("password_hash")):
        login_limiter.hit(key)
        raise HTTPException(403, "Current password is wrong")
    v = u.get("token_version", 0) + 1  # logs out every other device
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"password_hash": hash_secret(body.new_password), "token_version": v}})
    return {"token": sign_token(str(u["_id"]), v)}


@app.post("/api/me/recovery-code")
async def rotate_recovery(body: DeleteIn, u: dict = Depends(current_user)):
    key = f"password:{u['_id']}"
    login_limiter.guard(key)
    if not check_secret(body.password, u.get("password_hash")):
        login_limiter.hit(key)
        raise HTTPException(403, "Password is wrong")
    code = new_recovery_code()
    await db.users.update_one({"_id": u["_id"]}, {"$set": {"recovery_hash": hash_secret(code)}})
    return {"recovery_code": code}


@app.post("/api/me/delete")
async def delete_account(body: DeleteIn, u: dict = Depends(current_user)):
    key = f"password:{u['_id']}"
    login_limiter.guard(key)
    if not check_secret(body.password, u.get("password_hash")):
        login_limiter.hit(key)
        raise HTTPException(403, "Password is wrong")
    uid = str(u["_id"])
    p = await db.portfolios.find_one({"_id": uid}) or {}
    wallet_keys = [a["key"] for a in p.get("accounts") or [] if a.get("kind") == "crypto" and a.get("key")]
    if wallet_keys:  # cached on-chain balances of this account's wallets
        await db.crypto_balances.delete_many({"_id": {"$in": wallet_keys}})
    await db.ai_usage.delete_many({"_id": {"$regex": f"^{re.escape(uid)}:"}})
    await family.forget(u)
    await db.portfolios.delete_one({"_id": uid})
    await db.users.delete_one({"_id": u["_id"]})
    _ctx_cache.pop(uid, None)
    return {"deleted": True}


# ---------------- statements ----------------
MAX_ACCOUNTS = 25


async def _put_account(uid: str, acc: dict, was_demo: bool) -> None:
    """Add one account, or replace the one with the same key, without rewriting the others. Two uploads
    at once (two tabs, a wallet and a statement) or a removal in between can't undo each other."""
    now = acc["uploaded_at"]
    if was_demo:  # real data replaces the sample entirely
        await db.portfolios.update_one({"_id": uid, "is_demo": True}, {"$set": {"accounts": [], "is_demo": False}, "$unset": {"rta": "", "demat": ""}})
    for _ in range(3):
        r = await db.portfolios.update_one({"_id": uid, "accounts.key": acc["key"]}, {"$set": {"accounts.$": acc, "updated_at": now, "is_demo": False}})
        if r.matched_count:
            return
        try:
            await db.portfolios.update_one(
                {"_id": uid, "accounts.key": {"$ne": acc["key"]}, f"accounts.{MAX_ACCOUNTS - 1}": {"$exists": False}},
                {"$push": {"accounts": acc}, "$set": {"updated_at": now, "is_demo": False}},
                upsert=True,
            )
            return
        except DuplicateKeyError:
            continue  # the same account landed meanwhile (replace it), or the portfolio filled up
    raise HTTPException(409, f"You can add up to {MAX_ACCOUNTS} accounts. Remove one you no longer use first.")


@app.post("/api/statements", status_code=201)
async def upload_statement(request: Request, file: UploadFile = File(...), password: str = Form("", max_length=64), u: dict = Depends(current_user)):
    """One holdings statement (Excel, CSV or PDF) = one account. Read in memory; the file and its password are never saved or logged."""
    upload_limiter.check(f"upload:{u['_id']}")
    data = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"That file is over {settings.max_upload_mb} MB. Holdings statements are usually well under 1 MB.")
    if not data:
        raise HTTPException(400, "That file is empty")
    try:
        parsed = await asyncio.wait_for(asyncio.to_thread(imports.read_statement, data, file.filename or "statement", password), timeout=60)
    except imports.StatementError as e:
        raise HTTPException(422, str(e))
    except asyncio.TimeoutError:
        raise HTTPException(422, "This file took too long to read. Try the Excel or CSV version of the statement.")
    except Exception as e:  # never echo file contents back
        log.warning("statement read crashed: %s", type(e).__name__)
        raise HTTPException(422, "Kosh couldn't read this file. Upload your broker's or fund app's holdings statement as Excel, CSV or PDF.")
    finally:
        del data

    uid = str(u["_id"])
    now = datetime.now(UTC)
    p = await db.portfolios.find_one({"_id": uid}) or {}
    accounts = [] if p.get("is_demo") else list(p.get("accounts") or [])
    key = parsed.key()
    old = next((a for a in accounts if a.get("key") == key), None)
    if not old and len(accounts) >= MAX_ACCOUNTS:
        raise HTTPException(409, f"You can add up to {MAX_ACCOUNTS} accounts. Remove one you no longer use first.")
    acc_id = old["id"] if old else secrets.token_hex(5)
    label = parsed.label()
    if not old and any(a.get("label") == label for a in accounts):
        label = f"{label} ({sum(1 for a in accounts if a.get('label', '').startswith(label)) + 1})"
    elif old:
        label = old.get("label") or label
    today = (now + timedelta(hours=5, minutes=30)).date().isoformat()
    holdings = imports.to_holdings(parsed, label, acc_id, today)
    matched = await prices.match_funds(holdings["mf"])
    if holdings["us"]:
        rate = await prices.usd_inr()  # kept with the holdings in case the rate source is down later
        for x in holdings["us"]:
            x["fx"] = rate
    unpriced = [s for s in holdings["stocks"] if not s.get("isin") and s.get("symbol")]
    if unpriced:
        by_sym = await prices.isins_for_symbols([s["symbol"] for s in unpriced])
        for s in unpriced:
            s["isin"] = by_sym.get(s["symbol"])
    for m in holdings["mf"]:  # ids follow the ISIN once it's known, so a fund is the same holding in every upload
        if m.get("isin"):
            m["id"] = f"mf:{m['isin']}:{m.get('folio') or acc_id}"
    acc = {
        "id": acc_id,
        "key": key,
        "label": label,
        "broker": parsed.broker,
        "kind": parsed.kind,
        "filename": parsed.filename,
        "as_of": parsed.as_of or today,
        "uploaded_at": now,
        "counts": {k: len(v) for k, v in holdings.items()},
        "total": parsed.statement_total,
        "currency": parsed.currency,
        "unmatched_funds": sum(1 for m in holdings["mf"] if not m.get("isin")),
        "holdings": holdings,
    }
    await _put_account(uid, acc, was_demo=bool(p.get("is_demo")))
    # warm the fund-facts cache now, so the first dashboard load already has expense ratios and categories
    fund_isins = [m.get("isin") for m in holdings["mf"] if m.get("isin")]
    if fund_isins:
        _background.add(t := asyncio.create_task(enrich.fund_meta(fund_isins, budget=45)))
        t.add_done_callback(_background.discard)
    log.info("statement read: kind=%s rows=%s matched_funds=%s replaced=%s", parsed.kind, sum(acc["counts"].values()), matched, bool(old))
    return {"account": normalize.public(acc), "statement": normalize.as_statement(acc), "replaced": bool(old)}


# ---------------- crypto wallets (watch-only) ----------------
@app.post("/api/wallets", status_code=201)
async def add_wallet(body: WalletIn, u: dict = Depends(current_user)):
    """A public wallet address becomes an account. Kosh reads its balances from the blockchain; it never
    sees keys and can't move anything. The address itself is never logged."""
    upload_limiter.check(f"upload:{u['_id']}")
    try:
        family, address = crypto.classify(body.address)
    except crypto.WalletError as e:
        raise HTTPException(422, str(e))
    uid = str(u["_id"])
    now = datetime.now(UTC)
    p = await db.portfolios.find_one({"_id": uid}) or {}
    accounts = [] if p.get("is_demo") else list(p.get("accounts") or [])
    key = crypto.key_for(family, address)
    old = next((a for a in accounts if a.get("key") == key), None)
    if not old and len(accounts) >= MAX_ACCOUNTS:
        raise HTTPException(409, f"You can add up to {MAX_ACCOUNTS} accounts. Remove one you no longer use first.")
    acc_id = old["id"] if old else secrets.token_hex(5)
    app_name = "MetaMask" if body.source == "metamask" and family == "evm" else {"evm": "Wallet", "btc": "Bitcoin wallet", "sol": "Solana wallet"}[family]
    label = (body.label or "").strip() or (old or {}).get("label") or f"{app_name} {crypto.short(address)}"
    wallet = {"id": acc_id, "key": key, "label": label, "family": family, "address": address}
    try:
        items = await asyncio.wait_for(crypto.read_wallet(wallet), timeout=25)
    except crypto.WalletError as e:
        raise HTTPException(502, str(e))
    except asyncio.TimeoutError:
        raise HTTPException(502, "The blockchain took too long to answer. Try again in a minute.")
    await db.crypto_balances.replace_one({"_id": key}, {"_id": key, "at": now.timestamp(), "items": items}, upsert=True)
    px = await crypto.quotes([x["coin"] for x in items])
    total = round(sum(x["qty"] * px[x["coin"]]["price"] for x in items if x["coin"] in px), 2)
    acc = {
        **wallet,
        "broker": app_name,
        "kind": "crypto",
        "network": crypto.FAMILY_NAME[family],
        "filename": None,
        "as_of": None,  # live: there is no statement date
        "uploaded_at": now,
        "counts": {"crypto": len({x["coin"] for x in items})},
        "total": total,
        "currency": "INR",
        "unmatched_funds": 0,
        "holdings": {"crypto": items},
    }
    await _put_account(uid, acc, was_demo=bool(p.get("is_demo")))
    log.info("wallet added: family=%s coins=%s replaced=%s", family, acc["counts"]["crypto"], bool(old))
    return {"account": normalize.public(acc), "statement": normalize.as_statement(acc), "replaced": bool(old)}


async def _with_live_crypto(p: dict) -> dict:
    """The portfolio with each wallet's holdings swapped for a fresh (≤10 min old) on-chain read."""
    wallets = [a for a in p.get("accounts") or [] if a.get("kind") == "crypto"]
    if not wallets:
        return p
    live = await crypto.live_holdings(wallets)
    return {**p, "accounts": [{**a, "holdings": {"crypto": live.get(a["id"], [])}} if a.get("kind") == "crypto" else a for a in p["accounts"]]}


@app.delete("/api/statements/{account_id}")
async def remove_statement(account_id: str, u: dict = Depends(current_user)):
    uid = str(u["_id"])
    if account_id in normalize.LEGACY:
        await db.portfolios.update_one({"_id": uid}, {"$unset": {account_id: ""}})
        return {"removed": account_id}
    res = await db.portfolios.update_one({"_id": uid, "accounts.id": account_id}, {"$pull": {"accounts": {"id": account_id}}, "$set": {"updated_at": datetime.now(UTC)}})
    if not res.modified_count:
        raise HTTPException(404, "That account isn't in your portfolio")
    return {"removed": account_id}


# ---------------- fixed deposits (added by hand) ----------------
FD_KEY = "fd:manual"  # every FD a person adds lives in one "Fixed deposits" account


def _fd_doc(body: deposits.DepositIn) -> dict:
    return {
        "bank": body.bank,
        "label": body.label,
        "principal": round(body.principal, 2),
        "rate": round(body.rate, 3),
        "start": body.start.isoformat(),
        "maturity": body.maturity.isoformat(),
        "compounding": body.compounding,
        "payout": body.payout,
    }


@app.post("/api/deposits", status_code=201)
async def add_deposit(body: deposits.DepositIn, u: dict = Depends(current_user)):
    upload_limiter.check(f"upload:{u['_id']}")
    uid = str(u["_id"])
    now = datetime.now(UTC)
    fd = {"id": f"fd:{secrets.token_hex(5)}", **_fd_doc(body), "account": "Fixed deposits", "created_at": now}
    for _ in range(3):
        p = await db.portfolios.find_one({"_id": uid}) or {}
        acc = None if p.get("is_demo") else next((a for a in p.get("accounts") or [] if a.get("key") == FD_KEY), None)
        if acc:
            fd["account_id"] = acc["id"]
            r = await db.portfolios.update_one(
                {"_id": uid, "accounts": {"$elemMatch": {"key": FD_KEY, f"holdings.fd.{deposits.MAX_DEPOSITS - 1}": {"$exists": False}}}},
                {"$push": {"accounts.$.holdings.fd": fd}, "$inc": {"accounts.$.counts.fd": 1}, "$set": {"accounts.$.uploaded_at": now, "updated_at": now}},
            )
            if r.matched_count:
                return {"deposit": deposits.value(fd, _ist_now().date())}
            if len((acc.get("holdings") or {}).get("fd") or []) >= deposits.MAX_DEPOSITS:
                raise HTTPException(409, f"You can add up to {deposits.MAX_DEPOSITS} fixed deposits. Remove one that has matured first.")
            continue
        acc_id = secrets.token_hex(5)
        fd["account_id"] = acc_id
        new = {"id": acc_id, "key": FD_KEY, "label": "Fixed deposits", "broker": "Added by you", "kind": "fd", "filename": None, "as_of": None,
               "uploaded_at": now, "counts": {"fd": 1}, "total": None, "currency": "INR", "unmatched_funds": 0, "holdings": {"fd": [fd]}}
        await _put_account(uid, new, was_demo=bool(p.get("is_demo")))
        return {"deposit": deposits.value(fd, _ist_now().date())}
    raise HTTPException(409, "Couldn't save that deposit just now. Please try again.")


@app.put("/api/deposits/{deposit_id}")
async def edit_deposit(deposit_id: str, body: deposits.DepositIn, u: dict = Depends(current_user)):
    uid = str(u["_id"])
    sets = {f"accounts.$[a].holdings.fd.$[d].{k}": v for k, v in _fd_doc(body).items()}
    r = await db.portfolios.update_one(
        {"_id": uid, "accounts": {"$elemMatch": {"key": FD_KEY, "holdings.fd.id": deposit_id}}},
        {"$set": {**sets, "updated_at": datetime.now(UTC)}},
        array_filters=[{"a.key": FD_KEY}, {"d.id": deposit_id}],
    )
    if not r.matched_count:
        raise HTTPException(404, "That deposit isn't in your portfolio")
    p = await db.portfolios.find_one({"_id": uid})
    acc = next(a for a in p["accounts"] if a.get("key") == FD_KEY)
    fd = next(x for x in acc["holdings"]["fd"] if x["id"] == deposit_id)
    return {"deposit": deposits.value(fd, _ist_now().date())}


@app.delete("/api/deposits/{deposit_id}")
async def remove_deposit(deposit_id: str, u: dict = Depends(current_user)):
    uid = str(u["_id"])
    now = datetime.now(UTC)
    r = await db.portfolios.update_one(
        {"_id": uid, "accounts": {"$elemMatch": {"key": FD_KEY, "holdings.fd.id": deposit_id}}},
        {"$pull": {"accounts.$.holdings.fd": {"id": deposit_id}}, "$inc": {"accounts.$.counts.fd": -1}, "$set": {"updated_at": now}},
    )
    if not r.modified_count:
        raise HTTPException(404, "That deposit isn't in your portfolio")
    # the last one gone: the empty "Fixed deposits" account goes too
    await db.portfolios.update_one({"_id": uid, "accounts": {"$elemMatch": {"key": FD_KEY, "holdings.fd": {"$size": 0}}}}, {"$pull": {"accounts": {"key": FD_KEY}}, "$set": {"updated_at": now}})
    return {"removed": deposit_id}


@app.post("/api/demo")
async def load_demo(u: dict = Depends(current_user)):
    uid = str(u["_id"])
    current = await db.portfolios.find_one({"_id": uid}) or {}
    if normalize.uploads(current) and not current.get("is_demo"):
        raise HTTPException(409, "You already have your own statements loaded. Remove them first to try the sample.")
    now = datetime.now(UTC)
    accounts = demo_portfolio()
    for a in accounts:
        a["uploaded_at"] = now
    await db.portfolios.replace_one({"_id": uid}, {"_id": uid, "accounts": accounts, "is_demo": True, "investor": "Sample Investor", "updated_at": now}, upsert=True)
    return {"loaded": True}


# ---------------- portfolio ----------------
_refresh_task: asyncio.Task | None = None
_background: set[asyncio.Task] = set()  # keep references so fire-and-forget tasks aren't garbage-collected


async def _fresh_prices():
    """Give a due price refresh a few seconds; if it takes longer, show cached prices and let it finish."""
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(prices.refresh())
    try:
        await asyncio.wait_for(asyncio.shield(_refresh_task), timeout=6)
    except asyncio.TimeoutError:
        log.warning("price refresh still running; using cached prices")


def _live_total(acc: dict, summary: dict) -> dict:
    """A wallet's total is what it holds now, not what it held when it was added; deposits grow with interest."""
    kind = acc.get("kind")
    if kind not in ("crypto", "fd"):
        return acc
    total = sum(lot.get("value") or 0 for x in summary["holdings"].get(kind) or [] for lot in x["lots"] if lot.get("account_id") == acc["id"])
    return {**acc, "total": round(total, 2)}


@app.get("/api/portfolio")
async def get_portfolio(u: dict = Depends(current_user)):
    p = await db.portfolios.find_one({"_id": str(u["_id"])})
    accs = normalize.uploads(p or {})
    if not accs:
        return {"empty": True}
    await _fresh_prices()
    p = await _with_live_crypto(p)
    accs = normalize.uploads(p)
    summary = await analytics.summarize(normalize.merged(p), accs)
    m = await db.meta.find_one({"_id": "prices"}) or {}
    fx = await db.meta.find_one({"_id": "fx"}) or {}
    return {
        "empty": False,
        "is_demo": bool(p.get("is_demo")),
        "investor": p.get("investor"),
        "uploads": [_live_total(normalize.public(a), summary) for a in accs],
        "statements": [normalize.as_statement(a) for a in accs],
        "prices_updated": {"funds": m.get("amfi_at"), "stocks": m.get("nse_at"), "fx": fx.get("at")},
        **summary,
    }


@app.get("/api/portfolio/funds/{fund_id:path}")
async def fund_detail(fund_id: str, u: dict = Depends(current_user)):
    p = await db.portfolios.find_one({"_id": str(u["_id"])})
    fund = next((m for m in normalize.merged(p or {}).get("mf", []) if m["id"] == fund_id), None) if p else None
    if not fund:
        raise HTTPException(404, "Fund not found")
    return {"transactions": sorted(fund.get("transactions") or [], key=lambda t: t["date"], reverse=True)}


class _SafeCsv:
    """A cell that starts with = + - @ is run as a formula by Excel and Sheets. Names come from uploaded
    files, so text cells like that get a leading apostrophe. Numbers are written as numbers."""

    def __init__(self, w):
        self.w = w

    def writerow(self, row):
        self.w.writerow([f"'{c}" if isinstance(c, str) and c[:1] in ("=", "+", "-", "@", "\t", "\r") else c for c in row])


@app.get("/api/portfolio/export.csv")
async def export_csv(u: dict = Depends(current_user)):
    p = await db.portfolios.find_one({"_id": str(u["_id"])})
    accs = normalize.uploads(p or {})
    if not accs:
        raise HTTPException(404, "Nothing to export yet")
    p = await _with_live_crypto(p)
    s = await analytics.summarize(normalize.merged(p), normalize.uploads(p))
    buf = io.StringIO()
    w = _SafeCsv(csv.writer(buf))
    w.writerow(["Type", "Name", "ISIN / ticker", "Symbol", "Account / folio", "Units/Qty", "Price", "Price date", "Value (₹)", "Invested (₹)", "Expense ratio %"])
    for m in s["holdings"]["mf"]:
        er = (m.get("meta") or {}).get("expense_ratio")
        for lot in m["lots"]:
            where = lot.get("account") or ""
            if lot.get("folio"):
                where = f"{where} · folio {lot['folio']}".strip(" ·")
            w.writerow(["Mutual fund" if m.get("plan") != "etf" else "ETF", m["name"], m.get("isin"), "", where, lot.get("units"), m.get("price"), m.get("price_date"), lot.get("value"), lot.get("cost") or "", round(er * 100, 2) if er is not None else ""])
    for x in s["holdings"]["stocks"]:
        for lot in x["lots"]:
            w.writerow(["Stock", x["name"], x.get("isin"), x.get("symbol"), lot.get("account") or "", lot.get("qty"), x.get("price"), x.get("price_date"), lot.get("value"), lot.get("cost") or "", ""])
    for x in s["holdings"]["us"]:
        for lot in x["lots"]:
            w.writerow(["US stock", x["name"], x.get("symbol"), x.get("symbol"), lot.get("account") or "", lot.get("qty"), f"${x.get('price_usd')}" if x.get("price_usd") else "", x.get("price_date"), lot.get("value"), lot.get("cost") or "", ""])
    for x in s["holdings"]["crypto"]:
        for lot in x["lots"]:
            where = " · ".join(filter(None, [lot.get("account"), lot.get("network")]))
            w.writerow(["Crypto", x["name"], x.get("coin"), x.get("symbol"), where, f"{lot.get('qty') or 0:.10f}".rstrip("0").rstrip("."), x.get("price"), (x.get("price_date") or "")[:10], lot.get("value"), "", ""])
    for d in s["holdings"].get("fd") or []:
        w.writerow(["Fixed deposit", d["name"], "", "", f"{d['rate']}% a year · matures {d['maturity']}", "", "", "", d["value"], d["principal"], ""])
    for b in s["holdings"]["bonds"]:
        w.writerow(["Bond", b["name"], b.get("isin"), "", b.get("account") or "", b["qty"], "", b.get("as_of"), b["value"], b.get("cost") or "", ""])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="kosh-portfolio.csv"'})


# ---------------- family ----------------
def _holding_key(kind: str, x: dict) -> str:
    """The same holding in two people's portfolios: a fund or share by ISIN, a US stock by ticker, a coin by id."""
    ident = x.get("isin") or x.get("symbol") or x.get("coin") or x.get("name") or x.get("id")
    return f"{kind}:{ident}"


async def _member_view(user: dict, relation: str) -> dict:
    """One family member's numbers, from their own portfolio, priced the same way as their own dashboard."""
    uid = str(user["_id"])
    base = {"user_id": uid, "name": (user.get("name") or "").strip() or user["email"].split("@")[0], "email": user["email"], "relation": relation}
    p = await db.portfolios.find_one({"_id": uid})
    if not normalize.uploads(p or {}):
        return {**base, "empty": True}
    p = await _with_live_crypto(p)
    accs = normalize.uploads(p)
    s = await analytics.summarize(normalize.merged(p), accs)
    fd = s.get("fd") or {}
    invested = (s["mf"]["invested"] or 0) + (s["equity_gain"]["invested"] or 0) + (fd.get("invested") or 0)
    invested_value = (s["mf"]["invested_value"] or 0) + (s["equity_gain"]["invested_value"] or 0) + (fd.get("value") or 0)
    rows = []
    for kind in ("mf", "stocks", "us", "crypto", "bonds", "fd"):
        for x in s["holdings"].get(kind) or []:
            if (x.get("value") or 0) > 0:
                rows.append({"key": _holding_key(kind, x) if kind != "fd" else f"fd:{uid}:{x['id']}", "name": x["name"], "kind": kind, "value": round(x["value"], 2)})
    nps = s["holdings"].get("nps") or {}
    if nps.get("value"):
        rows.append({"key": "nps", "name": "NPS", "kind": "nps", "value": round(nps["value"], 2)})
    rows.sort(key=lambda r: -r["value"])
    return {
        **base,
        "empty": False,
        "is_demo": bool(p.get("is_demo")),
        "total": s["total"],
        "day_change": s["day_change"],
        "invested": round(invested, 2) if invested else None,
        "invested_value": round(invested_value, 2) if invested else None,
        "gain": round(invested_value - invested, 2) if invested else None,
        "accounts": len(accs),
        "holdings_count": len(rows),
        "allocation": [{"key": a["key"], "label": a["label"], "value": a["value"]} for a in s["allocation"]],
        "_rows": rows,
    }


@app.get("/api/family/dashboard")
async def family_dashboard(u: dict = Depends(current_user)):
    """You and everyone you're linked with: each person's totals, and the family's combined. Only accepted,
    direct links count, and a sample portfolio is never added to the family's totals."""
    people = await family.linked_people(str(u["_id"]))
    await _fresh_prices()
    views = await asyncio.gather(_member_view(u, "self"), *[_member_view(m["user"], m["relation"]) for m in people])
    counted = [v for v in views if not v.get("empty") and not v.get("is_demo")]
    total = sum(v["total"] for v in counted)
    invested = sum(v["invested"] or 0 for v in counted)
    invested_value = sum(v["invested_value"] or 0 for v in counted)
    alloc: dict[str, dict] = {}
    combined: dict[str, dict] = {}
    for v in counted:
        for a in v["allocation"]:
            slot = alloc.setdefault(a["key"], {"key": a["key"], "label": a["label"], "value": 0.0})
            slot["value"] += a["value"]
        for r in v["_rows"]:
            slot = combined.setdefault(r["key"], {"name": r["name"], "kind": r["kind"], "value": 0.0, "owners": []})
            slot["value"] += r["value"]
            slot["owners"].append({"user_id": v["user_id"], "name": v["name"], "value": r["value"]})
    for v in views:
        rows = v.pop("_rows", [])
        if not v.get("empty"):
            v["top"] = [{"name": r["name"], "kind": r["kind"], "value": r["value"]} for r in rows[:5]]
            v["share"] = v["total"] / total if total and any(c is v for c in counted) else None
    holdings = sorted(combined.values(), key=lambda h: -h["value"])
    for h in holdings:
        h["value"] = round(h["value"], 2)
        h["owners"].sort(key=lambda o: -o["value"])
    return {
        "members": list(views),
        "total": round(total, 2),
        "day_change": round(sum(v["day_change"] for v in counted), 2),
        "invested": round(invested, 2) if invested else None,
        "invested_value": round(invested_value, 2) if invested else None,
        "gain": round(invested_value - invested, 2) if invested else None,
        "counted": len(counted),
        "allocation": sorted(({**a, "value": round(a["value"], 2), "share": a["value"] / total if total else 0} for a in alloc.values()), key=lambda a: -a["value"]),
        "holdings": holdings[:25],
        "shared_holdings": sum(1 for h in holdings if len(h["owners"]) > 1),
    }


# ---------------- the assistant ----------------
class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=8000)


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=20)


AI_DAILY_LIMIT = int(os.getenv("AI_DAILY_LIMIT", "60"))
ask_limiter = RateLimiter(limit=8, window=60)  # per user per minute; the free models allow about 10
_ctx_cache: dict[str, tuple[float, str, assistant.Context]] = {}


def _ist_now() -> datetime:
    return datetime.now(UTC) + timedelta(hours=5, minutes=30)


async def _assistant_context(u: dict) -> assistant.Context | None:
    """The digest, search index and tools for this user's portfolio, reused for 10 minutes or until it changes."""
    uid = str(u["_id"])
    p = await db.portfolios.find_one({"_id": uid})
    if not normalize.uploads(p or {}):
        return None
    stamp = str(p.get("updated_at"))
    hit = _ctx_cache.get(uid)
    if hit and hit[1] == stamp and time.monotonic() - hit[0] < 600:
        return hit[2]
    await _fresh_prices()
    p = await _with_live_crypto(p)
    summary = await analytics.summarize(normalize.merged(p), normalize.uploads(p))
    ctx = assistant.build(summary, _ist_now().strftime("%A %d %B %Y"))
    if len(_ctx_cache) > 200:
        _ctx_cache.pop(min(_ctx_cache, key=lambda k: _ctx_cache[k][0]))
    _ctx_cache[uid] = (time.monotonic(), stamp, ctx)
    return ctx


def _usage_key(uid: str) -> str:
    return f"{uid}:{_ist_now().date().isoformat()}"


@app.get("/api/ask/status")
async def ask_status(u: dict = Depends(current_user)):
    chain = llm.models()
    doc = await db.ai_usage.find_one({"_id": _usage_key(str(u["_id"]))}) or {}
    return {
        "enabled": bool(chain),
        "model": chain[0].label if chain else None,
        "provider": chain[0].provider if chain else None,
        "used": doc.get("n", 0),
        "limit": AI_DAILY_LIMIT,
    }


def _sse(ev: dict) -> str:
    return f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"


@app.post("/api/ask")
async def ask(body: AskIn, u: dict = Depends(current_user)):
    """Answer one question about the user's portfolio as a stream of server-sent events (see llm.converse)."""
    if not llm.enabled():
        raise HTTPException(503, "The assistant isn't set up yet.")
    uid = str(u["_id"])
    ask_limiter.check(uid)
    canned = assistant.off_topic(body.question)
    if canned:  # clearly not about money: a fixed reply, no model call, doesn't use up the day's questions
        async def decline():
            yield _sse({"type": "delta", "text": canned})
            yield _sse({"type": "done", "model": "Kosh"})
        return StreamingResponse(decline(), media_type="text/event-stream", headers={"Cache-Control": "no-store"})
    key = _usage_key(uid)
    doc = await db.ai_usage.find_one_and_update({"_id": key}, {"$inc": {"n": 1}, "$setOnInsert": {"at": datetime.now(UTC)}}, upsert=True, return_document=True)
    used = doc["n"]
    if used > AI_DAILY_LIMIT:
        await db.ai_usage.update_one({"_id": key}, {"$inc": {"n": -1}})
        raise HTTPException(429, f"That's all {AI_DAILY_LIMIT} questions for today. The count resets at midnight.")
    ctx = await _assistant_context(u)
    if ctx is None:
        await db.ai_usage.update_one({"_id": key}, {"$inc": {"n": -1}})
        raise HTTPException(404, "Add a statement first, then ask about it.")
    history = [t.model_dump() for t in body.history if t.content.strip()]
    question = body.question.strip()
    messages, docs, scope = assistant.messages_for(ctx, question, history)

    async def events():
        ok = False
        if not scope.empty:
            n = len({id(p.holding) for p in ctx.positions if scope.matches(p)})
            yield _sse({"type": "scope", "label": scope.label(), "holdings": n, "carried": scope.carried})
        yield _sse({"type": "sources", "items": [{"title": d.title, "kind": d.kind} for d in docs]})
        text, round_start = "", 0
        try:
            async for ev in llm.converse(messages, assistant.TOOL_SPECS, ctx.tools.run, assistant.TOOL_LABEL):
                if ev["type"] == "round":
                    round_start = len(text)
                elif ev["type"] == "delta":
                    text += ev["text"]
                elif ev["type"] == "reset":
                    text = text[:round_start]
                elif ev["type"] == "done":
                    ok = True
                    line = verify.disclaimer(text)
                    if line:
                        yield _sse({"type": "delta", "text": f"\n\n{line}"})
                    sources = [m.get("content") or "" for m in messages] + [question] + [t["content"] for t in history if t["role"] == "user"]
                    unchecked = verify.ungrounded(text, sources)
                    if unchecked:
                        log.info("assistant unchecked_figures=%d", len(unchecked))
                        yield _sse({"type": "check", "unverified": unchecked})
                yield _sse(ev)
        except Exception as e:  # never leak internals into the chat
            log.exception("assistant failed: %s", type(e).__name__)
            yield _sse({"type": "error", "message": "Something went wrong while answering. Try again."})
        if not ok:  # a failed answer doesn't use up the day's allowance
            await db.ai_usage.update_one({"_id": key}, {"$inc": {"n": -1}})
        yield _sse({"type": "usage", "used": used if ok else used - 1, "limit": AI_DAILY_LIMIT})
        log.info("assistant answered=%s", ok)  # no question text in logs

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------------- ops ----------------
@app.get("/health")
async def health():
    try:
        await db.client.admin.command("ping")
        ok = True
    except Exception:
        ok = False
    return {"ok": True, "db": ok}


@app.post("/internal/refresh-prices")
async def refresh_prices(x_jobs_secret: str = Header("")):
    """Called by a scheduler every few hours in production, so the first visitor never waits."""
    if not settings.jobs_secret or not hmac.compare_digest(x_jobs_secret, settings.jobs_secret):
        raise HTTPException(403, "Forbidden")
    result = await prices.refresh(force=True)
    try:
        result["finder"] = await finder.refresh()
    except Exception as e:  # the finder must never break the price refresh
        log.warning("finder refresh failed: %s", e)
        result["finder"] = f"failed: {e}"
    return {"ok": True, "result": result}


def main() -> None:
    import uvicorn

    uvicorn.run("kosh_api.main:app", host="0.0.0.0", port=settings.port, proxy_headers=True, forwarded_allow_ips="*")
