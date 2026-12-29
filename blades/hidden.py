"""Times of a synced calendar that its owner does not want in Blades.

They are subtracted whenever events are read, and the synced busy times stay as they are, so
showing a time again works at once. A hidden time belongs to one connection document: after a
disconnect it has no effect any more, even if it could not be deleted.
"""

import hashlib
from datetime import datetime

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from .auth import DB, CurrentUser
from .db import object_id
from .models import ProviderName, Times, time_out

router = APIRouter(prefix="/hidden-times", tags=["hidden times"])

MAX_PER_USER = 1000


class HiddenTimeIn(Times):
    provider: ProviderName


class HiddenTimeOut(BaseModel):
    id: str
    provider: ProviderName
    start: str
    end: str
    all_day: bool


def hidden_out(hidden: dict) -> HiddenTimeOut:
    return HiddenTimeOut(
        id=str(hidden["_id"]),
        provider=hidden["provider"],
        start=time_out(hidden["start"], hidden["all_day"]),
        end=time_out(hidden["end"], hidden["all_day"]),
        all_day=hidden["all_day"],
    )


@router.get("")
async def list_hidden_times(user: CurrentUser, db: DB) -> list[HiddenTimeOut]:
    connections = await db.calendar_connections.distinct("_id", {"user_id": user["_id"]})
    hidden = db.hidden_times.find({"connection_id": {"$in": connections}}).sort([("start", 1), ("_id", 1)])
    return [hidden_out(h) async for h in hidden]


@router.post("", status_code=201)
async def hide_time(body: HiddenTimeIn, user: CurrentUser, db: DB, response: Response) -> HiddenTimeOut:
    start, end = body.times()
    overlapping = {"start": {"$lt": end}, "end": {"$gt": start}, "all_day": body.all_day}
    owned = {"user_id": user["_id"], "provider": body.provider}
    connection = await db.calendar_connections.find_one(owned | {"busy": {"$elemMatch": overlapping}}, {"_id": 1})
    if connection is None:
        raise HTTPException(404, "There is no synced time to hide here")

    key = {"connection_id": connection["_id"], "start": start, "end": end, "all_day": body.all_day}
    hidden, created = await get_or_insert(key, owned, db)
    # Checked after saving: a disconnect or removal meanwhile either deletes this record or is noticed here.
    if not await db.calendar_connections.count_documents({"_id": connection["_id"]}):
        await db.hidden_times.delete_many({"connection_id": connection["_id"]})
        raise HTTPException(404, "This calendar was disconnected")
    if not created:
        response.status_code = 200
    return hidden_out(hidden)


async def get_or_insert(key: dict, owned: dict, db: AsyncDatabase) -> tuple[dict, bool]:
    if existing := await db.hidden_times.find_one(key):
        return existing, False
    mine = {"user_id": owned["user_id"]}
    too_many = HTTPException(409, f"You can hide at most {MAX_PER_USER} times. Show some again first")
    if await db.hidden_times.count_documents(mine) >= MAX_PER_USER:
        raise too_many
    hidden = key | owned
    try:
        await db.hidden_times.insert_one(hidden)  # adds _id
    except DuplicateKeyError:  # the same request arrived twice at once
        if existing := await db.hidden_times.find_one(key):
            return existing, False
        raise HTTPException(409, "This time was shown again a moment ago, try again") from None
    # Counted again, because several requests can pass the first check together.
    if await db.hidden_times.count_documents(mine) > MAX_PER_USER:
        await db.hidden_times.delete_one({"_id": hidden["_id"]})
        raise too_many
    return hidden, True


@router.delete("/{hidden_id}", status_code=204)
async def show_time_again(hidden_id: str, user: CurrentUser, db: DB) -> None:
    result = await db.hidden_times.delete_one({"_id": object_id(hidden_id), "user_id": user["_id"]})
    if not result.deleted_count:
        raise HTTPException(404, "Hidden time not found")


async def hidden_by_connection(connection_ids: set[ObjectId], db: AsyncDatabase) -> dict[ObjectId, list[dict]]:
    found: dict[ObjectId, list[dict]] = {}
    async for hidden in db.hidden_times.find({"connection_id": {"$in": list(connection_ids)}}):
        found.setdefault(hidden["connection_id"], []).append(hidden)
    return found


def affects(hidden: dict, block: dict) -> bool:
    return (
        hidden["all_day"] == block["all_day"] and hidden["start"] < block["end"] and hidden["end"] > block["start"]
    )


def visible_pieces(block: dict, hidden_times: list[dict]) -> list[dict]:
    """What is left of a synced block. The first piece keeps the block's id."""
    pieces, start = [], block["start"]
    for hidden in sorted((h for h in hidden_times if affects(h, block)), key=lambda h: h["start"]):
        if hidden["start"] > start:
            pieces.append((start, hidden["start"]))
        start = max(start, hidden["end"])
    if start < block["end"]:
        pieces.append((start, block["end"]))
    return [
        block | {"_id": piece_id(block["_id"], start) if n else block["_id"], "start": start, "end": end}
        for n, (start, end) in enumerate(pieces)
    ]


def piece_id(block_id: ObjectId, start: datetime) -> ObjectId:
    """The same on every read, and it looks like any other synced event's id (see random_id)."""
    return ObjectId(hashlib.sha256(block_id.binary + start.isoformat().encode()).digest()[:12])
