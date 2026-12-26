"""Request dependencies shared by every router."""

from bson import ObjectId
from fastapi import Depends, HTTPException

from . import db
from .security import read_token


async def current_user(payload: dict = Depends(read_token)) -> dict:
    try:
        u = await db.users.find_one({"_id": ObjectId(payload.get("sub"))})
    except Exception:
        u = None
    if not u or u.get("token_version", 0) != payload.get("v"):
        raise HTTPException(401, "Your session has ended. Please log in again.")
    return u
