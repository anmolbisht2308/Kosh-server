"""Family: link two Kosh accounts by email so each can see the other's portfolio.

How a link works:
  1. One person adds the other's email (and what they are to them: mother, spouse, ...). That is an invite.
  2. The other person sees the invite in Kosh when they log in with that email (or sign up with it later),
     and accepts or declines it. Nothing is shared until they accept.
  3. Once accepted, both see each other in the family tree and the family dashboard.
  4. Either person can unlink at any time; sharing stops at once, both ways.

Links are between two people only. If A is linked with B and B with C, A does not see C: C agreed to share
with B, not with A.

Privacy: inviting an email says the same thing whether or not it has a Kosh account, so nobody can use
invites to find out who uses Kosh. Pending invites expire after 30 days.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ASCENDING
from pymongo.errors import DuplicateKeyError

from . import db
from .deps import current_user
from .security import RateLimiter

router = APIRouter(prefix="/api/family")

links = db.db.family_links
MAX_FAMILY = 12  # linked people plus invites still waiting, per person
INVITE_DAYS = 30
invite_limiter = RateLimiter(limit=20, window=60 * 60)  # invites sent per person per hour
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,}$", re.I)

# What someone is to you, and how many generations above (+) or below (-) you they sit in the tree.
GENERATION = {
    "spouse": 0, "partner": 0, "brother": 0, "sister": 0, "sibling": 0, "cousin": 0, "other": 0,
    "mother": 1, "father": 1, "parent": 1, "mother_in_law": 1, "father_in_law": 1, "uncle": 1, "aunt": 1,
    "grandmother": 2, "grandfather": 2, "grandparent": 2,
    "son": -1, "daughter": -1, "child": -1, "son_in_law": -1, "daughter_in_law": -1, "nephew": -1, "niece": -1,
    "grandson": -2, "granddaughter": -2, "grandchild": -2,
}
Relation = Literal[
    "spouse", "partner", "brother", "sister", "sibling", "cousin", "other",
    "mother", "father", "parent", "mother_in_law", "father_in_law", "uncle", "aunt",
    "grandmother", "grandfather", "grandparent",
    "son", "daughter", "child", "son_in_law", "daughter_in_law", "nephew", "niece",
    "grandson", "granddaughter", "grandchild",
]
# If they call you X, a sensible guess for what you call them (the person accepting can change it).
INVERSE = {
    "spouse": "spouse", "partner": "partner", "brother": "sibling", "sister": "sibling", "sibling": "sibling", "cousin": "cousin",
    "other": "other", "mother": "child", "father": "child", "parent": "child", "mother_in_law": "child", "father_in_law": "child",
    "uncle": "nephew", "aunt": "nephew", "grandmother": "grandchild", "grandfather": "grandchild", "grandparent": "grandchild",
    "son": "parent", "daughter": "parent", "child": "parent", "son_in_law": "parent", "daughter_in_law": "parent",
    "nephew": "uncle", "niece": "uncle", "grandson": "grandparent", "granddaughter": "grandparent", "grandchild": "grandparent",
}


async def ensure_indexes() -> None:
    await links.create_index([("from_uid", ASCENDING), ("to_email", ASCENDING)], unique=True)
    await links.create_index([("to_email", ASCENDING), ("status", ASCENDING)])
    await links.create_index([("to_uid", ASCENDING), ("status", ASCENDING)])
    # an invite nobody answers disappears by itself; accepted links have no expires_at and stay
    await links.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0, partialFilterExpression={"status": "pending"})


class InviteIn(BaseModel):
    email: str = Field(max_length=254)
    relation: Relation = "other"


class AcceptIn(BaseModel):
    relation: Relation | None = None


def _now() -> datetime:
    return datetime.now(UTC)


def _oid(raw: str) -> ObjectId:
    try:
        return ObjectId(raw)
    except Exception:
        raise HTTPException(404, "That invite or link doesn't exist any more")


def _display(u: dict) -> str:
    return (u.get("name") or "").strip() or u["email"].split("@")[0]


def _live_pending() -> dict:
    return {"status": "pending", "expires_at": {"$gt": _now()}}


async def _count(uid: str) -> int:
    """Linked people plus invites this person sent that are still waiting."""
    return await links.count_documents({"$or": [{"status": "active", "$or": [{"from_uid": uid}, {"to_uid": uid}]}, {"from_uid": uid, **_live_pending()}]})


async def _linked(a: str, b: str) -> bool:
    return bool(await links.find_one({"status": "active", "$or": [{"from_uid": a, "to_uid": b}, {"from_uid": b, "to_uid": a}]}))


async def linked_people(uid: str) -> list[dict]:
    """Everyone this person is linked with right now: [{link_id, user, relation, since}]. Only accepted links,
    only direct ones, and only people whose account still exists."""
    out = []
    async for l in links.find({"status": "active", "$or": [{"from_uid": uid}, {"to_uid": uid}]}).sort("accepted_at", ASCENDING):
        mine = l["from_uid"] == uid
        other = l["to_uid"] if mine else l["from_uid"]
        try:
            u = await db.users.find_one({"_id": ObjectId(other)})
        except Exception:
            u = None
        if not u:
            continue
        out.append({"link_id": str(l["_id"]), "user": u, "relation": (l.get("rel_from") if mine else l.get("rel_to")) or "other", "since": l.get("accepted_at")})
    return out


async def forget(u: dict) -> None:
    """On account deletion: every link and invite this person was part of goes with them."""
    uid = str(u["_id"])
    await links.delete_many({"$or": [{"from_uid": uid}, {"to_uid": uid}, {"to_email": u["email"], "status": "pending"}]})


@router.get("")
async def overview(u: dict = Depends(current_user)):
    uid = str(u["_id"])
    members = [
        {"link_id": m["link_id"], "user_id": str(m["user"]["_id"]), "name": _display(m["user"]), "email": m["user"]["email"], "relation": m["relation"], "since": m["since"]}
        for m in await linked_people(uid)
    ]
    incoming = []
    async for l in links.find({"to_email": u["email"], "from_uid": {"$ne": uid}, **_live_pending()}).sort("created_at", ASCENDING):
        try:
            inviter = await db.users.find_one({"_id": ObjectId(l["from_uid"])})
        except Exception:
            inviter = None
        if not inviter:
            continue
        rel = l.get("rel_from") or "other"
        incoming.append({"id": str(l["_id"]), "name": _display(inviter), "email": inviter["email"], "they_call_you": rel, "suggested": INVERSE.get(rel, "other"), "created_at": l["created_at"]})
    outgoing = [
        {"id": str(l["_id"]), "email": l["to_email"], "relation": l.get("rel_from") or "other", "created_at": l["created_at"], "expires_at": l["expires_at"]}
        async for l in links.find({"from_uid": uid, **_live_pending()}).sort("created_at", ASCENDING)
    ]
    return {"me": {"user_id": uid, "name": _display(u), "email": u["email"]}, "members": members, "incoming": incoming, "outgoing": outgoing, "limit": MAX_FAMILY}


@router.post("/invites", status_code=201)
async def invite(body: InviteIn, u: dict = Depends(current_user)):
    uid = str(u["_id"])
    invite_limiter.check(f"invite:{uid}")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Enter a valid email address")
    if email == u["email"]:
        raise HTTPException(400, "That's your own email. Add a family member's email instead.")
    old = await links.find_one({"from_uid": uid, "to_email": email})
    if old and old["status"] == "active":
        raise HTTPException(409, "You're already linked with this person.")
    if old and old.get("expires_at") and old["expires_at"] > _now():
        raise HTTPException(409, "You've already invited this email. It's waiting for them to accept.")
    if old:  # an expired invite the clean-up hasn't removed yet
        await links.delete_one({"_id": old["_id"], "status": "pending"})
    target = await db.users.find_one({"email": email})
    if target:
        tid = str(target["_id"])
        if await _linked(uid, tid):
            raise HTTPException(409, "You're already linked with this person.")
        if await links.find_one({"from_uid": tid, "to_email": u["email"], **_live_pending()}):
            raise HTTPException(409, "This person has already invited you. Accept their invite on this page.")
    if await _count(uid) >= MAX_FAMILY:
        raise HTTPException(409, f"You can link up to {MAX_FAMILY} family members, counting invites still waiting. Remove one first.")
    now = _now()
    doc = {"from_uid": uid, "to_email": email, "to_uid": None, "status": "pending", "rel_from": body.relation, "rel_to": None, "created_at": now, "expires_at": now + timedelta(days=INVITE_DAYS)}
    try:
        res = await links.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(409, "You've already invited this email. It's waiting for them to accept.")
    # The same answer whether or not this email has a Kosh account, so invites can't be used to find out.
    return {"invite": {"id": str(res.inserted_id), "email": email, "relation": body.relation, "created_at": now, "expires_at": doc["expires_at"]}}


@router.post("/invites/{invite_id}/accept")
async def accept(invite_id: str, body: AcceptIn, u: dict = Depends(current_user)):
    uid = str(u["_id"])
    oid = _oid(invite_id)
    l = await links.find_one({"_id": oid, "to_email": u["email"], "from_uid": {"$ne": uid}, **_live_pending()})
    if not l:
        raise HTTPException(404, "That invite doesn't exist any more. It may have been withdrawn or expired.")
    try:
        inviter = await db.users.find_one({"_id": ObjectId(l["from_uid"])})
    except Exception:
        inviter = None
    if not inviter:
        await links.delete_one({"_id": oid})
        raise HTTPException(404, "The account that invited you no longer exists.")
    if await _linked(uid, l["from_uid"]):
        await links.delete_one({"_id": oid, "status": "pending"})
        return {"linked": True}
    if await _count(uid) >= MAX_FAMILY:
        raise HTTPException(409, f"You can link up to {MAX_FAMILY} family members, counting invites still waiting. Remove one first.")
    relation = body.relation or INVERSE.get(l.get("rel_from") or "other", "other")
    res = await links.update_one(
        {"_id": oid, "to_email": u["email"], **_live_pending()},
        {"$set": {"status": "active", "to_uid": uid, "rel_to": relation, "accepted_at": _now()}, "$unset": {"expires_at": ""}},
    )
    if not res.modified_count:
        raise HTTPException(404, "That invite doesn't exist any more. It may have been withdrawn or expired.")
    # an invite you had sent them the other way is now answered too
    await links.delete_many({"from_uid": uid, "to_email": inviter["email"], "status": "pending"})
    return {"linked": True}


@router.post("/invites/{invite_id}/decline")
async def decline(invite_id: str, u: dict = Depends(current_user)):
    res = await links.delete_one({"_id": _oid(invite_id), "to_email": u["email"], "status": "pending"})
    if not res.deleted_count:
        raise HTTPException(404, "That invite doesn't exist any more")
    return {"declined": True}


@router.delete("/invites/{invite_id}")
async def withdraw(invite_id: str, u: dict = Depends(current_user)):
    res = await links.delete_one({"_id": _oid(invite_id), "from_uid": str(u["_id"]), "status": "pending"})
    if not res.deleted_count:
        raise HTTPException(404, "That invite doesn't exist any more")
    return {"withdrawn": True}


@router.delete("/links/{link_id}")
async def unlink(link_id: str, u: dict = Depends(current_user)):
    """Either person can end a link. Sharing stops both ways at once."""
    uid = str(u["_id"])
    res = await links.delete_one({"_id": _oid(link_id), "status": "active", "$or": [{"from_uid": uid}, {"to_uid": uid}]})
    if not res.deleted_count:
        raise HTTPException(404, "You aren't linked with this person")
    return {"unlinked": True}
