"""Joining the club with its one invite code."""

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, StringConstraints
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB, Coach, Config, CurrentUser
from .models import UserOut
from .users import user_out

router = APIRouter(tags=["club"])

ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # without 0 O 1 I L
MAX_TRIES, TRY_WINDOW = 10, timedelta(hours=1)


class JoinIn(BaseModel):
    code: Annotated[str, StringConstraints(max_length=100)]


class InviteOut(BaseModel):
    code: str


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(10))


def normalize(code: str) -> str:
    return re.sub(r"[\s\-\u2010-\u2015\u2212]", "", code).upper()  # phones may type long dashes


async def current_code(db: DB) -> str:
    async def get_or_create() -> dict:
        return await db.club.find_one_and_update(
            {"_id": "invite"},
            {"$setOnInsert": {"code": new_code()}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

    try:
        return (await get_or_create())["code"]
    except DuplicateKeyError:  # created by another request at the same moment
        return (await get_or_create())["code"]


def invite_out(code: str) -> InviteOut:
    return InviteOut(code=f"{code[:5]}-{code[5:]}")


@router.get("/invite")
async def get_invite(coach: Coach, db: DB) -> InviteOut:
    return invite_out(await current_code(db))


@router.post("/invite/rotate")
async def rotate_invite(coach: Coach, db: DB) -> InviteOut:
    code = new_code()
    await current_code(db)  # makes sure there is one to replace
    await db.club.update_one({"_id": "invite"}, {"$set": {"code": code}})
    return invite_out(code)


@router.post("/join")
async def join(body: JoinIn, user: CurrentUser, db: DB, settings: Config) -> UserOut:
    if not user.get("member"):
        # Count the try before checking the code, so simultaneous requests cannot get extra ones.
        if not await count_try(user, db):
            raise HTTPException(429, "Too many wrong codes. Try again in an hour")
        if not secrets.compare_digest(normalize(body.code).encode(), (await current_code(db)).encode()):
            raise HTTPException(403, "That invite code isn't right")
        await db.users.update_one({"_id": user["_id"]}, {"$set": {"member": True}, "$unset": {"join_tries": ""}})
        user["member"] = True
    return user_out(user, user, settings)


async def count_try(user: dict, db: DB) -> bool:
    """Record a try, unless this user already had MAX_TRIES in the last hour."""
    now = datetime.now(UTC)
    recent = {
        "$filter": {"input": {"$ifNull": ["$join_tries", []]}, "cond": {"$gt": ["$$this", now - TRY_WINDOW]}}
    }
    result = await db.users.update_one(
        {"_id": user["_id"], "$expr": {"$lt": [{"$size": recent}, MAX_TRIES]}},
        [{"$set": {"join_tries": {"$concatArrays": [recent, [now]]}}}],
    )
    return result.matched_count == 1
