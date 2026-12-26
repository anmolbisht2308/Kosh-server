"""The API end to end, against a real local MongoDB: who can see and change what, sessions, account
deletion, exports, and uploads that arrive at the same time. Skipped when no local mongod is running.

    mongod --dbpath /tmp/kosh-test-db &        # once
    uv run pytest tests/test_routes.py
"""

import asyncio
import io
import socket
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient


def _mongo_up() -> bool:
    from urllib.parse import urlparse

    from conftest import TEST_URI

    u = urlparse(TEST_URI)
    try:
        socket.create_connection((u.hostname, u.port or 27017), timeout=0.5).close()
        return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(not _mongo_up(), reason="needs a local mongod (KOSH_TEST_MONGO, default 127.0.0.1:27017)")
aio = pytest.mark.asyncio(loop_scope="session")

import importlib  # noqa: E402

from kosh_api import db, family, security  # noqa: E402  (after conftest set the test database)

main = importlib.import_module("kosh_api.main")  # the package also exports a main() entry point
from kosh_api.config import settings  # noqa: E402

PASSWORD = "correct horse battery"
n = 0


def zerodha(client_id: str, qty: int = 4, name: str = "TCS") -> bytes:
    return f"Client ID,{client_id}\nInstrument,ISIN,Qty.,Avg. cost,LTP,Cur. val\n{name},INE467B01029,{qty},3000,2856.55,{qty * 2856.55}\n".encode()


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def clean_db():
    assert db.db.name.endswith("_test")
    await db.client.drop_database(db.db.name)
    await db.ensure_indexes()
    await family.ensure_indexes()
    yield
    await db.client.drop_database(db.db.name)


@pytest.fixture(autouse=True)
def fresh_limits():
    for mod in (security, main, family):  # every in-memory limiter starts empty for each test
        for lim in vars(mod).values():
            if isinstance(lim, security.RateLimiter):
                lim.hits.clear()


@pytest_asyncio.fixture(loop_scope="session")
async def api():
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as c:
        yield c


async def signup(api, name="Test Person"):
    global n
    n += 1
    email = f"user{n}.{datetime.now().timestamp():.0f}@example.com"
    r = await api.post("/api/auth/signup", json={"email": email, "password": PASSWORD, "name": name})
    assert r.status_code == 201, r.text
    d = r.json()
    return {"email": email, "token": d["token"], "id": d["user"]["id"], "recovery": d["recovery_code"], "h": {"authorization": f"Bearer {d['token']}"}}


async def upload(api, user, data: bytes, name="holdings.csv"):
    return await api.post("/api/statements", files={"file": (name, data, "text/csv")}, headers=user["h"])


# ---------------- isolation ----------------
@aio
async def test_one_users_statements_are_invisible_and_untouchable_to_another(api):
    a, b = await signup(api, "Alice"), await signup(api, "Bob")
    r = await upload(api, a, zerodha("AB1234"))
    assert r.status_code == 201
    acc_id = r.json()["account"]["id"]

    assert (await api.get("/api/portfolio", headers=b["h"])).json() == {"empty": True}
    assert (await api.get("/api/portfolio/export.csv", headers=b["h"])).status_code == 404
    assert (await api.delete(f"/api/statements/{acc_id}", headers=b["h"])).status_code == 404
    p = (await api.get("/api/portfolio", headers=a["h"])).json()
    assert [u["id"] for u in p["uploads"]] == [acc_id]  # still Alice's, untouched
    fund_ids = [m["id"] for m in p["holdings"]["mf"]]
    for fid in fund_ids:
        assert (await api.get(f"/api/portfolio/funds/{fid}", headers=b["h"])).status_code == 404


@aio
async def test_the_sample_of_one_user_never_shows_for_another(api):
    a, b = await signup(api), await signup(api)
    assert (await api.post("/api/demo", headers=a["h"])).status_code == 200
    assert (await api.get("/api/portfolio", headers=a["h"])).json()["is_demo"] is True
    assert (await api.get("/api/portfolio", headers=b["h"])).json() == {"empty": True}


@aio
async def test_every_private_route_needs_a_login(api):
    for method, path in [("GET", "/api/portfolio"), ("GET", "/api/auth/me"), ("GET", "/api/portfolio/export.csv"), ("POST", "/api/demo"),
                         ("DELETE", "/api/statements/abc"), ("GET", "/api/ask/status"), ("GET", "/api/portfolio/funds/x"),
                         ("GET", "/api/family"), ("GET", "/api/family/dashboard"), ("POST", "/api/family/invites"),
                         ("POST", "/api/family/invites/abc/accept"), ("POST", "/api/family/invites/abc/decline"),
                         ("DELETE", "/api/family/invites/abc"), ("DELETE", "/api/family/links/abc"),
                         ("GET", "/api/finder/cards/questions"), ("GET", "/api/finder/funds/questions"),
                         ("POST", "/api/finder/cards"), ("POST", "/api/finder/funds")]:
        assert (await api.request(method, path)).status_code == 401, path


# ---------------- sessions ----------------
@aio
async def test_expired_forged_and_revoked_tokens_are_refused(api):
    u = await signup(api)
    now = datetime.now(UTC)
    expired = jwt.encode({"sub": u["id"], "v": 0, "iat": now - timedelta(days=40), "exp": now - timedelta(days=10)}, settings.jwt_secret, algorithm="HS256")
    forged = jwt.encode({"sub": u["id"], "v": 0, "iat": now, "exp": now + timedelta(days=1)}, "a-different-secret-that-is-long-enough-x", algorithm="HS256")
    unsigned = jwt.encode({"sub": u["id"], "v": 0}, None, algorithm="none") if hasattr(jwt, "encode") else ""
    for t in (expired, forged, unsigned, "garbage"):
        assert (await api.get("/api/auth/me", headers={"authorization": f"Bearer {t}"})).status_code == 401

    r = await api.post("/api/me/password", json={"current_password": PASSWORD, "new_password": "a whole new password"}, headers=u["h"])
    assert r.status_code == 200
    assert (await api.get("/api/auth/me", headers=u["h"])).status_code == 401  # the old token is dead everywhere
    assert (await api.get("/api/auth/me", headers={"authorization": f"Bearer {r.json()['token']}"})).status_code == 200


@aio
async def test_wrong_password_is_refused_for_password_change_recovery_and_delete(api):
    u = await signup(api)
    assert (await api.post("/api/me/password", json={"current_password": "nope nope", "new_password": "something longer"}, headers=u["h"])).status_code == 403
    assert (await api.post("/api/me/recovery-code", json={"password": "nope nope"}, headers=u["h"])).status_code == 403
    assert (await api.post("/api/me/delete", json={"password": "nope nope"}, headers=u["h"])).status_code == 403
    assert (await api.get("/api/auth/me", headers=u["h"])).status_code == 200


@aio
async def test_a_rotated_recovery_code_replaces_the_old_one(api):
    u = await signup(api)
    new = (await api.post("/api/me/recovery-code", json={"password": PASSWORD}, headers=u["h"])).json()["recovery_code"]
    old_try = await api.post("/api/auth/recover", json={"email": u["email"], "recovery_code": u["recovery"], "new_password": "another password"})
    assert old_try.status_code == 401
    ok = await api.post("/api/auth/recover", json={"email": u["email"], "recovery_code": new, "new_password": "another password"})
    assert ok.status_code == 200
    again = await api.post("/api/auth/recover", json={"email": u["email"], "recovery_code": new, "new_password": "yet another one"})
    assert again.status_code == 401  # single use


@aio
async def test_login_for_an_unknown_email_takes_as_long_as_a_wrong_password(api, monkeypatch):
    calls = []
    real = security.check_secret
    monkeypatch.setattr(security, "check_secret", lambda raw, h: calls.append(h) or real(raw, h))
    r = await api.post("/api/auth/login", json={"email": "nobody.here@example.com", "password": "whatever"})
    assert r.status_code == 401
    assert calls and calls[0]  # a real bcrypt comparison ran against the dummy hash


# ---------------- deleting an account ----------------
@aio
async def test_deleting_an_account_removes_everything_it_owned(api):
    u = await signup(api)
    await upload(api, u, zerodha("CD5678"))
    await db.ai_usage.insert_one({"_id": f"{u['id']}:2026-12-25", "n": 3, "at": datetime.now(UTC)})
    await db.portfolios.update_one({"_id": u["id"]}, {"$push": {"accounts": {"id": "w1", "key": "evm:testwallet", "kind": "crypto", "label": "Mine"}}})
    await db.crypto_balances.insert_one({"_id": "evm:testwallet", "at": 0, "items": []})

    assert (await api.post("/api/me/delete", json={"password": PASSWORD}, headers=u["h"])).status_code == 200
    assert await db.users.count_documents({"email": u["email"]}) == 0
    assert await db.portfolios.count_documents({"_id": u["id"]}) == 0
    assert await db.ai_usage.count_documents({"_id": {"$regex": f"^{u['id']}:"}}) == 0
    assert await db.crypto_balances.count_documents({"_id": "evm:testwallet"}) == 0
    assert (await api.get("/api/portfolio", headers=u["h"])).status_code == 401


# ---------------- uploads ----------------
@aio
async def test_two_uploads_at_the_same_moment_both_survive(api):
    u = await signup(api)
    rs = await asyncio.gather(*(upload(api, u, zerodha(f"ZZ{i:04d}")) for i in range(5)))
    assert all(r.status_code == 201 for r in rs), [r.text for r in rs]
    p = (await api.get("/api/portfolio", headers=u["h"])).json()
    assert len(p["uploads"]) == 5


@aio
async def test_a_removal_during_an_upload_is_not_undone(api):
    u = await signup(api)
    first = (await upload(api, u, zerodha("RM0001"))).json()["account"]["id"]
    await asyncio.gather(api.delete(f"/api/statements/{first}", headers=u["h"]), upload(api, u, zerodha("RM0002")))
    ids = [x["id"] for x in (await api.get("/api/portfolio", headers=u["h"])).json()["uploads"]]
    assert first not in ids and len(ids) == 1


@aio
async def test_same_account_uploaded_again_replaces_it_and_the_sample_goes(api):
    u = await signup(api)
    await api.post("/api/demo", headers=u["h"])
    await upload(api, u, zerodha("RP0001", qty=4))
    r = await upload(api, u, zerodha("RP0001", qty=7))
    assert r.json()["replaced"] is True
    p = (await api.get("/api/portfolio", headers=u["h"])).json()
    assert p["is_demo"] is False and len(p["uploads"]) == 1
    assert p["holdings"]["stocks"][0]["qty"] == 7


@aio
async def test_the_account_cap_holds(api, monkeypatch):
    monkeypatch.setattr(main, "MAX_ACCOUNTS", 3)
    u = await signup(api)
    codes = [(await upload(api, u, zerodha(f"CP{i:04d}"))).status_code for i in range(4)]
    assert codes == [201, 201, 201, 409]


@aio
async def test_an_oversized_upload_is_refused_before_it_is_read(api):
    u = await signup(api)
    big = b"x" * ((settings.max_upload_mb + 2) * 1024 * 1024)
    r = await upload(api, u, big)
    assert r.status_code == 413


@aio
async def test_removing_an_account_updates_the_portfolio_stamp(api):
    u = await signup(api)
    acc = (await upload(api, u, zerodha("ST0001"))).json()["account"]["id"]
    before = (await db.portfolios.find_one({"_id": u["id"]}))["updated_at"]
    await asyncio.sleep(0.01)
    assert (await api.delete(f"/api/statements/{acc}", headers=u["h"])).status_code == 200
    assert (await db.portfolios.find_one({"_id": u["id"]}))["updated_at"] > before  # the assistant's cache sees the change


# ---------------- export ----------------
@aio
async def test_export_defuses_spreadsheet_formulas_from_uploaded_names(api):
    u = await signup(api)
    await upload(api, u, zerodha("EX0001", name="=HYPERLINK(\"http://evil\")"))
    body = (await api.get("/api/portfolio/export.csv", headers=u["h"])).text
    assert "=HYPERLINK" not in body.replace("'=HYPERLINK", "")


# ---------------- limits ----------------
def test_checking_a_limit_stores_nothing():
    lim = security.RateLimiter(limit=3, window=60)
    for i in range(1000):
        lim.guard(f"k{i}")
    assert len(lim.hits) == 0


# ---------------- family ----------------
async def invite(api, frm, email, relation="mother"):
    return await api.post("/api/family/invites", json={"email": email, "relation": relation}, headers=frm["h"])


async def family_of(api, user):
    return (await api.get("/api/family", headers=user["h"])).json()


async def dashboard(api, user):
    r = await api.get("/api/family/dashboard", headers=user["h"])
    assert r.status_code == 200, r.text
    return r.json()


async def link(api, a, b, relation="spouse"):
    r = await invite(api, a, b["email"], relation)
    assert r.status_code == 201, r.text
    r = await api.post(f"/api/family/invites/{r.json()['invite']['id']}/accept", json={}, headers=b["h"])
    assert r.status_code == 200, r.text
    return next(m["link_id"] for m in (await family_of(api, a))["members"] if m["user_id"] == b["id"])


@aio
async def test_nothing_is_shared_until_the_invite_is_accepted(api):
    a, b = await signup(api, "Asha"), await signup(api, "Bhanu")
    await upload(api, a, zerodha("FA0001", qty=10))
    await upload(api, b, zerodha("FB0001", qty=3))
    r = await invite(api, a, b["email"], "son")
    assert r.status_code == 201
    inv = r.json()["invite"]["id"]

    for who in (a, b):  # waiting: each still sees only themself
        d = await dashboard(api, who)
        assert [m["user_id"] for m in d["members"]] == [who["id"]]
    fb = await family_of(api, b)
    assert fb["members"] == [] and len(fb["incoming"]) == 1
    assert fb["incoming"][0]["name"] == "Asha" and fb["incoming"][0]["they_call_you"] == "son" and fb["incoming"][0]["suggested"] == "parent"
    assert [o["email"] for o in (await family_of(api, a))["outgoing"]] == [b["email"]]

    r = await api.post(f"/api/family/invites/{inv}/accept", json={"relation": "mother"}, headers=b["h"])
    assert r.status_code == 200
    da, db_ = await dashboard(api, a), await dashboard(api, b)
    assert {m["user_id"] for m in da["members"]} == {a["id"], b["id"]} == {m["user_id"] for m in db_["members"]}
    assert next(m for m in da["members"] if m["user_id"] == b["id"])["relation"] == "son"
    assert next(m for m in db_["members"] if m["user_id"] == a["id"])["relation"] == "mother"
    assert da["total"] == db_["total"] == round(sum(m["total"] for m in da["members"]), 2)
    tcs = next(h for h in da["holdings"] if h["kind"] == "stocks")
    assert {o["name"] for o in tcs["owners"]} == {"Asha", "Bhanu"} and da["shared_holdings"] == 1
    assert (await family_of(api, b))["incoming"] == [] and (await family_of(api, a))["outgoing"] == []


@aio
async def test_either_person_can_unlink_and_sharing_stops_both_ways(api):
    for breaker in ("inviter", "invitee"):
        a, b = await signup(api), await signup(api)
        await upload(api, b, zerodha("UB0001"))
        link_id = await link(api, a, b)
        who = a if breaker == "inviter" else b
        assert (await api.delete(f"/api/family/links/{link_id}", headers=who["h"])).status_code == 200
        for x in (a, b):
            assert len((await dashboard(api, x))["members"]) == 1
            assert (await family_of(api, x))["members"] == []
        assert (await api.delete(f"/api/family/links/{link_id}", headers=a["h"])).status_code == 404


@aio
async def test_a_stranger_cannot_accept_withdraw_or_break_someone_elses_link(api):
    a, b, c = await signup(api), await signup(api), await signup(api)
    inv = (await invite(api, a, b["email"])).json()["invite"]["id"]
    assert (await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=c["h"])).status_code == 404
    assert (await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=a["h"])).status_code == 404  # not your own
    assert (await api.post(f"/api/family/invites/{inv}/decline", headers=c["h"])).status_code == 404
    assert (await api.delete(f"/api/family/invites/{inv}", headers=c["h"])).status_code == 404
    assert (await api.delete(f"/api/family/invites/{inv}", headers=b["h"])).status_code == 404  # only the sender withdraws
    assert (await family_of(api, c))["incoming"] == []
    await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=b["h"])
    link_id = (await family_of(api, a))["members"][0]["link_id"]
    assert (await api.delete(f"/api/family/links/{link_id}", headers=c["h"])).status_code == 404
    assert len((await dashboard(api, c))["members"]) == 1
    assert len((await dashboard(api, a))["members"]) == 2
    for bad in ("not-an-id", "0" * 24):
        assert (await api.post(f"/api/family/invites/{bad}/accept", json={}, headers=b["h"])).status_code == 404
        assert (await api.delete(f"/api/family/links/{bad}", headers=b["h"])).status_code == 404


@aio
async def test_links_are_not_passed_along(api):
    a, b, c = await signup(api, "A"), await signup(api, "B"), await signup(api, "C")
    await upload(api, c, zerodha("NC0001"))
    await link(api, a, b)
    await link(api, b, c)
    assert {m["user_id"] for m in (await dashboard(api, a))["members"]} == {a["id"], b["id"]}
    assert {m["user_id"] for m in (await dashboard(api, b))["members"]} == {a["id"], b["id"], c["id"]}


@aio
async def test_an_invite_says_the_same_thing_whether_or_not_the_email_has_an_account(api):
    a, b = await signup(api), await signup(api)
    known = await invite(api, a, b["email"])
    unknown = await invite(api, a, f"nobody.{datetime.now().timestamp()}@example.com")
    assert known.status_code == unknown.status_code == 201
    assert set(known.json()["invite"]) == set(unknown.json()["invite"])


@aio
async def test_an_invite_to_someone_new_waits_for_them_to_sign_up(api):
    a = await signup(api, "Early")
    email = f"later.{datetime.now().timestamp()}@example.com"
    assert (await invite(api, a, email, "daughter")).status_code == 201
    r = await api.post("/api/auth/signup", json={"email": email, "password": PASSWORD, "name": "Later"})
    later = {"id": r.json()["user"]["id"], "email": email, "h": {"authorization": f"Bearer {r.json()['token']}"}}
    incoming = (await family_of(api, later))["incoming"]
    assert [i["name"] for i in incoming] == ["Early"]


@aio
async def test_invite_mistakes_are_refused(api):
    a, b = await signup(api), await signup(api)
    assert (await invite(api, a, a["email"])).status_code == 400
    assert (await invite(api, a, "not an email")).status_code == 400
    assert (await api.post("/api/family/invites", json={"email": b["email"], "relation": "pet"}, headers=a["h"])).status_code == 400
    assert (await invite(api, a, b["email"])).status_code == 201
    assert (await invite(api, a, b["email"].upper())).status_code == 409  # already waiting
    assert (await invite(api, b, a["email"])).status_code == 409  # they already invited you: accept instead
    inv = (await family_of(api, b))["incoming"][0]["id"]
    await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=b["h"])
    assert (await invite(api, b, a["email"])).status_code == 409  # already linked
    assert (await invite(api, a, b["email"])).status_code == 409


@aio
async def test_declined_withdrawn_and_expired_invites_cannot_be_accepted(api):
    a, b = await signup(api), await signup(api)
    inv = (await invite(api, a, b["email"])).json()["invite"]["id"]
    assert (await api.post(f"/api/family/invites/{inv}/decline", headers=b["h"])).status_code == 200
    assert (await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=b["h"])).status_code == 404

    inv = (await invite(api, a, b["email"])).json()["invite"]["id"]  # declining doesn't block asking again
    assert (await api.delete(f"/api/family/invites/{inv}", headers=a["h"])).status_code == 200
    assert (await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=b["h"])).status_code == 404

    inv = (await invite(api, a, b["email"])).json()["invite"]["id"]
    await family.links.update_one({"_id": family.ObjectId(inv)}, {"$set": {"expires_at": datetime.now(UTC) - timedelta(minutes=1)}})
    assert (await family_of(api, b))["incoming"] == []
    assert (await api.post(f"/api/family/invites/{inv}/accept", json={}, headers=b["h"])).status_code == 404
    assert (await invite(api, a, b["email"])).status_code == 201  # an expired invite can be sent again
    assert len((await dashboard(api, b))["members"]) == 1


@aio
async def test_deleting_an_account_ends_its_family_links(api):
    a, b, c = await signup(api), await signup(api), await signup(api)
    await link(api, a, b)
    await invite(api, c, b["email"])
    assert (await api.post("/api/me/delete", json={"password": PASSWORD}, headers=b["h"])).status_code == 200
    assert len((await dashboard(api, a))["members"]) == 1
    assert (await family_of(api, a))["members"] == []
    assert await family.links.count_documents({"$or": [{"from_uid": b["id"]}, {"to_uid": b["id"]}, {"to_email": b["email"]}]}) == 0


@aio
async def test_a_family_members_sample_portfolio_is_not_added_to_the_family_total(api):
    a, b = await signup(api), await signup(api)
    await upload(api, a, zerodha("DA0001"))
    assert (await api.post("/api/demo", headers=b["h"])).status_code == 200
    await link(api, a, b)
    d = await dashboard(api, a)
    mine = next(m for m in d["members"] if m["user_id"] == a["id"])
    theirs = next(m for m in d["members"] if m["user_id"] == b["id"])
    assert theirs["is_demo"] is True and d["counted"] == 1 and d["total"] == mine["total"]


@aio
async def test_the_family_cap_holds(api, monkeypatch):
    monkeypatch.setattr(family, "MAX_FAMILY", 2)
    a = await signup(api)
    for i in range(2):
        assert (await invite(api, a, f"cap{i}.{datetime.now().timestamp()}@example.com")).status_code == 201
    assert (await invite(api, a, f"cap9.{datetime.now().timestamp()}@example.com")).status_code == 409


# ---------------- fixed deposits ----------------
FD_BODY = {"bank": "State Bank of India", "label": "Tax saver", "principal": 100000, "rate": 7, "start": "2025-01-01", "maturity": "2030-01-01", "compounding": "quarterly", "payout": "cumulative"}


@aio
async def test_a_fixed_deposit_counts_everywhere_and_can_be_edited_and_removed(api):
    u = await signup(api)
    r = await api.post("/api/deposits", json=FD_BODY, headers=u["h"])
    assert r.status_code == 201, r.text
    dep = r.json()["deposit"]
    assert dep["value"] > 100000 and dep["maturity_value"] > dep["value"]

    p = (await api.get("/api/portfolio", headers=u["h"])).json()
    assert p["empty"] is False and p["total"] == pytest.approx(dep["value"], abs=1)
    assert [d["id"] for d in p["holdings"]["fd"]] == [dep["id"]]
    assert any(a["key"] == "fd" for a in p["allocation"])
    debt = next(c for c in p["breakdown"] if c["key"] == "debt")
    assert [s["label"] for s in debt["subs"]] == ["Fixed deposits"] and debt["invested"] == 100000
    acc = next(a for a in p["uploads"] if a["kind"] == "fd")
    assert acc["total"] == pytest.approx(dep["value"], abs=1)
    assert "Fixed deposit" in (await api.get("/api/portfolio/export.csv", headers=u["h"])).text

    r = await api.put(f"/api/deposits/{dep['id']}", json={**FD_BODY, "principal": 200000}, headers=u["h"])
    assert r.status_code == 200 and r.json()["deposit"]["principal"] == 200000
    second = (await api.post("/api/deposits", json={**FD_BODY, "bank": "HDFC Bank", "label": None}, headers=u["h"])).json()["deposit"]
    p = (await api.get("/api/portfolio", headers=u["h"])).json()
    assert len(p["holdings"]["fd"]) == 2 and sum(1 for a in p["uploads"] if a["kind"] == "fd") == 1  # one account for all FDs

    for d in (dep["id"], second["id"]):
        assert (await api.delete(f"/api/deposits/{d}", headers=u["h"])).status_code == 200
    assert (await api.get("/api/portfolio", headers=u["h"])).json() == {"empty": True}  # the empty account went too


@aio
async def test_one_users_deposits_are_invisible_and_untouchable_to_another(api):
    a, b = await signup(api), await signup(api)
    dep = (await api.post("/api/deposits", json=FD_BODY, headers=a["h"])).json()["deposit"]
    assert (await api.get("/api/portfolio", headers=b["h"])).json() == {"empty": True}
    assert (await api.put(f"/api/deposits/{dep['id']}", json=FD_BODY, headers=b["h"])).status_code == 404
    assert (await api.delete(f"/api/deposits/{dep['id']}", headers=b["h"])).status_code == 404
    assert len((await api.get("/api/portfolio", headers=a["h"])).json()["holdings"]["fd"]) == 1
    for method, path in [("POST", "/api/deposits"), ("PUT", "/api/deposits/x"), ("DELETE", "/api/deposits/x")]:
        assert (await api.request(method, path)).status_code == 401


@aio
async def test_an_impossible_deposit_is_refused_with_a_plain_message(api):
    u = await signup(api)
    r = await api.post("/api/deposits", json={**FD_BODY, "maturity": "2024-01-01"}, headers=u["h"])
    assert r.status_code == 400 and "maturity date" in r.json()["error"]
    assert (await api.post("/api/deposits", json={**FD_BODY, "rate": 0}, headers=u["h"])).status_code == 400
    assert (await api.get("/api/portfolio", headers=u["h"])).json() == {"empty": True}


@aio
async def test_a_deposit_replaces_the_sample_and_shows_in_the_family_dashboard(api):
    a, b = await signup(api, "Saver"), await signup(api)
    assert (await api.post("/api/demo", headers=a["h"])).status_code == 200
    dep = (await api.post("/api/deposits", json=FD_BODY, headers=a["h"])).json()["deposit"]
    p = (await api.get("/api/portfolio", headers=a["h"])).json()
    assert p["is_demo"] is False and [u_["kind"] for u_ in p["uploads"]] == ["fd"]
    await link(api, a, b)
    d = await dashboard(api, b)
    saver = next(m for m in d["members"] if m["user_id"] == a["id"])
    assert saver["total"] == pytest.approx(dep["value"], abs=1) and saver["invested"] == 100000
    assert any(h["kind"] == "fd" for h in d["holdings"])


# ---------------- finder ----------------
from kosh_api import finder  # noqa: E402

FINDER_FUNDS = [
    {"_id": "INFTEST00001", "bucket": "flexi_cap", "name": "Alpha Flexi Cap", "house": "Alpha Mutual Fund", "r1": 0.1, "r3": 0.15, "r5": 0.18, "er": 0.006, "aum_cr": 50_000, "vol": 0.13},
    {"_id": "INFTEST00002", "bucket": "flexi_cap", "name": "Beta Flexi Cap", "house": "Beta Mutual Fund", "r1": 0.1, "r3": 0.14, "r5": 0.16, "er": 0.005, "aum_cr": 9_000, "vol": 0.11},
    {"_id": "INFTEST00003", "bucket": "mid_cap", "name": "Gamma Mid Cap", "house": "Gamma Mutual Fund", "r1": 0.1, "r3": 0.2, "r5": 0.22, "er": 0.007, "aum_cr": 20_000, "vol": 0.18},
    {"_id": "INFTEST00004", "bucket": "liquid", "name": "Delta Liquid", "house": "Delta Mutual Fund", "r1": 0.068, "r3": None, "r5": None, "er": 0.002, "aum_cr": 30_000, "vol": 0.003},
]
WEALTH = {"goal": "wealth", "horizon_wealth": "10_plus", "drop": "more", "priority": "returns"}


async def seed_finder(version="v1"):
    await finder.funds_col.delete_many({})
    await finder.funds_col.insert_many([dict(f, at=datetime.now(UTC)) for f in FINDER_FUNDS])
    await db.meta.update_one({"_id": "finder"}, {"$set": {"funds_version": version}}, upsert=True)
    await finder.ensure_indexes()
    return await finder.refresh()


@aio
async def test_every_answer_combination_is_worked_out_and_stored_then_served_from_the_store(api):
    out = await seed_finder()
    assert out == {"cards": 870, "funds": 96}
    assert await finder.results.count_documents({"quiz": "cards"}) == 870
    assert await finder.results.count_documents({"quiz": "funds", "version": "v1"}) == 96
    assert await finder.refresh() == {}  # nothing changed, nothing redone
    u = await signup(api)
    qs = (await api.get("/api/finder/cards/questions", headers=u["h"])).json()
    assert qs["paths"] == 870 and qs["questions"][0]["id"] == "need"
    a = {"need": "shopping", "fee": "free", "shop_where": "amazon", "upi": "no", "spend": "mid"}
    r = (await api.post("/api/finder/cards", json={"answers": a}, headers=u["h"])).json()
    stored = await finder.results.find_one({"_id": "cards:" + r["key"]})
    assert r["result"]["pick"]["id"] == stored["result"]["pick"]["id"] == "amazon-pay-icici"
    f = (await api.post("/api/finder/funds", json={"answers": WEALTH}, headers=u["h"])).json()["result"]
    assert [p["isin"] for p in f["picks"]] == ["INFTEST00001", "INFTEST00003"]
    assert not any(p["held"] for p in f["picks"])


@aio
async def test_incomplete_or_made_up_answers_are_refused(api):
    u = await signup(api)
    for body in ({"answers": {"need": "shopping"}}, {"answers": {**WEALTH, "priority": "luck"}}, {"answers": "x"}):
        r = await api.post("/api/finder/funds" if "goal" in str(body) else "/api/finder/cards", json=body, headers=u["h"])
        assert r.status_code in (400, 422), body
    assert (await api.post("/api/finder/loans", json={"answers": {}}, headers=u["h"])).status_code in (400, 422)


@aio
async def test_fund_results_are_redone_when_fund_data_changes(api):
    await seed_finder("v1")
    await finder.funds_col.update_one({"_id": "INFTEST00002"}, {"$set": {"r5": 0.25}})
    await db.meta.update_one({"_id": "finder"}, {"$set": {"funds_version": "v2"}})
    u = await signup(api)
    f = (await api.post("/api/finder/funds", json={"answers": WEALTH}, headers=u["h"])).json()["result"]
    assert f["picks"][0]["isin"] == "INFTEST00002"
    assert (await finder.results.find_one({"_id": "funds:" + finder.Quiz.key(WEALTH)}))["version"] == "v2"
    assert await finder.refresh() == {"funds": 96}  # the rest of the stale paths are redone in one go
    assert await finder.results.count_documents({"quiz": "funds", "version": {"$ne": "v2"}}) == 0


@aio
async def test_a_fund_you_already_hold_is_marked_for_you_and_no_one_else(api):
    await seed_finder("v3")
    await db.prices.update_one({"_id": "INFTEST00001"}, {"$set": {"kind": "mf", "base": "alpha flexi cap fund"}}, upsert=True)
    await db.prices.update_one({"_id": "INFTEST09999"}, {"$set": {"kind": "mf", "base": "alpha flexi cap fund", "plan": "regular"}}, upsert=True)
    owner, other = await signup(api), await signup(api)
    holding = {"isin": "INFTEST09999", "name": "ALPHA FLEXI CAP FUND - REGULAR", "units": 10, "held_in": "folio", "folio": "1"}
    await db.portfolios.update_one({"_id": owner["id"]}, {"$set": {"accounts": [{"id": "a1", "key": "cas:x", "label": "CAS", "kind": "mf", "holdings": {"mf": [holding]}}]}}, upsert=True)
    mine = (await api.post("/api/finder/funds", json={"answers": WEALTH}, headers=owner["h"])).json()["result"]["picks"]
    theirs = (await api.post("/api/finder/funds", json={"answers": WEALTH}, headers=other["h"])).json()["result"]["picks"]
    assert [p["held"] for p in mine] == [True, False]
    assert [p["held"] for p in theirs] == [False, False]
    assert "held" not in (await finder.results.find_one({"_id": "funds:" + finder.Quiz.key(WEALTH)}))["result"]["picks"][0]
