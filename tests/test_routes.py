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

from kosh_api import db, security  # noqa: E402  (after conftest set the test database)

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
    yield
    await db.client.drop_database(db.db.name)


@pytest.fixture(autouse=True)
def fresh_limits():
    for mod in (security, main):  # every in-memory limiter starts empty for each test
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
                         ("DELETE", "/api/statements/abc"), ("GET", "/api/ask/status"), ("GET", "/api/portfolio/funds/x")]:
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
