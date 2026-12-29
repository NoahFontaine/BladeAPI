"""Connecting an outside account and syncing it on request, the same for every kind (see kinds.py).

The endpoints in calendars.py and fitness.py are thin wrappers around these functions.
"""

import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Annotated

from bson import ObjectId
from fastapi import HTTPException, Request
from pydantic import BaseModel, StringConstraints
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB
from .config import Settings
from .db import MEMBER, delete_calendars
from .kinds import KIND_OF
from .models import time_out
from .providers import AccessRevoked, ConsentRequired, Provider, ProviderError, Tokens
from .sync import encrypt

STATE_LIFETIME = timedelta(minutes=10)
SYNC_GAP = timedelta(seconds=60)
MAX_WAIT = timedelta(seconds=30)  # for another sync of the same connection
FAILURE_PAUSE = timedelta(seconds=15)
EXCHANGE_TIMEOUT = 15  # seconds


class ConnectOut(BaseModel):
    connect_url: str


class CompleteIn(BaseModel):
    code: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    state: Annotated[str, StringConstraints(min_length=1, max_length=512)]


def status(name: str, configured: bool, connection: dict | None) -> dict:
    """The fields that every kind of connection shows."""
    found = connection or {}
    synced_at = found.get("last_synced_at")
    return {
        "provider": name,
        "configured": configured,
        "connected": connection is not None,
        "needs_reconnect": found.get("needs_reconnect", False),
        "last_synced_at": synced_at and time_out(synced_at, all_day=False),
        "last_error": found.get("last_error"),
    }


def get_provider(request: Request, name: str) -> Provider:
    provider = request.app.state.providers.get(name)
    if provider is None:
        raise HTTPException(503, KIND_OF[name].not_configured(name))
    return provider


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


async def start_connecting(name: str, request: Request, user: dict, db: DB) -> ConnectOut:
    provider = get_provider(request, name)
    state = secrets.token_urlsafe(provider.STATE_BYTES)
    await db.calendar_states.insert_one(  # for every kind; the name is from when there were only calendars
        {
            "_id": hash_state(state),
            "user_id": user["_id"],
            "provider": name,
            "expires_at": request.app.state.clock.now() + STATE_LIFETIME,
        }
    )
    return ConnectOut(connect_url=provider.connect_url(state))


async def finish_connecting(name: str, body: CompleteIn, request: Request, user: dict, db: DB) -> dict:
    """Return the connection document, after its first sync."""
    provider, kind, now = get_provider(request, name), KIND_OF[name], request.app.state.clock.now()
    state = await db.calendar_states.find_one_and_delete(
        {
            "_id": hash_state(body.state),
            "user_id": user["_id"],
            "provider": name,
            "expires_at": {"$gt": now},
        }
    )
    used = HTTPException(400, f"{kind.link} has expired or was already used. Connect again")
    if state is None:
        raise used
    try:
        async with asyncio.timeout(EXCHANGE_TIMEOUT):
            tokens = await provider.exchange(body.code)
    except ConsentRequired as error:
        raise HTTPException(502, str(error)) from None
    except AccessRevoked:
        raise used from None
    except ProviderError as error:
        raise HTTPException(502, str(error)) from None
    except TimeoutError:
        raise HTTPException(502, f"{kind.the} took too long to answer. Connect again") from None

    connection = await save_connection(db, request.app.state.settings, user["_id"], name, tokens, now)
    if not await db.users.count_documents(MEMBER | {"_id": user["_id"]}):  # removed by a coach meanwhile
        await delete_everything(request, db, user["_id"])
        raise HTTPException(403, "You are no longer a member of this club")
    # It is connected now, so a failed first sync is reported in last_error, not as a failed request.
    result = await request.app.state.syncer.run(connection, tokens)
    return result.connection if result else connection


async def delete_fitness(request: Request, db: DB, owner: dict) -> None:
    """Delete the fitness connections of `owner` ({"user_id"}, maybe with {"provider"}), then revoke the access."""
    # Looked up only once: a connection made while WHOOP is being asked is a new one, and stays.
    found = await db.fitness_connections.distinct("_id", owner)
    deleted = [await db.fitness_connections.find_one_and_delete({"_id": i}, projection={"workouts": 0}) for i in found]
    for connection in filter(None, deleted):
        await request.app.state.syncer.revoke(connection)


async def delete_everything(request: Request, db: DB, user_id: ObjectId) -> None:
    """All connections of someone who is no longer a member."""
    await delete_calendars(db, {"user_id": user_id})
    await delete_fitness(request, db, {"user_id": user_id})


async def save_connection(
    db: DB, settings: Settings, user_id: ObjectId, provider: str, tokens: Tokens, now: datetime
) -> dict:
    kind = KIND_OF[provider]
    update = {
        "$set": kind.on_connect()
        | {
            "refresh_token": encrypt(settings, tokens.refresh),
            "grant": ObjectId(),  # tells syncs that started before a reconnect to give up
            "needs_reconnect": False,
            "last_error": None,
            "last_failed_at": None,
            "failures": 0,
            "blocked_until": None,
            "next_sync_at": now + kind.interval,  # the first sync follows right away and sets it again
            "lease": None,
            "lease_until": None,
        },
        "$setOnInsert": kind.new_connection(),
    }

    async def upsert() -> dict:
        return await db[kind.collection].find_one_and_update(
            {"user_id": user_id, "provider": provider}, update, upsert=True, return_document=ReturnDocument.AFTER
        )

    try:
        return await upsert()
    except DuplicateKeyError:  # two tabs connected at once
        return await upsert()


async def sync_now(name: str, request: Request, user: dict, db: DB) -> dict:
    """Return the connection document as it is after the sync."""
    get_provider(request, name)
    kind, syncer, clock = KIND_OF[name], request.app.state.syncer, request.app.state.clock
    give_up_at = clock.now() + MAX_WAIT
    while True:
        connection = await db[kind.collection].find_one({"user_id": user["_id"], "provider": name}, {kind.copy: 0})
        if connection is None:
            raise HTTPException(404, f"{kind.this} is not connected")
        now, synced_at = clock.now(), connection["last_synced_at"]
        recent = synced_at is not None and now - synced_at < SYNC_GAP and not connection["last_error"]
        if recent or connection["needs_reconnect"]:
            return connection
        blocked_until = connection.get("blocked_until")
        if blocked_until and now < blocked_until:  # the provider asked us to wait
            raise HTTPException(502, connection["last_error"])
        # Not again right after a failure. This is also how requests that waited learn that the sync failed.
        failed_at = connection.get("last_failed_at")
        if failed_at and now - failed_at < FAILURE_PAUSE:
            raise HTTPException(502, connection["last_error"])

        if result := await syncer.run(connection):
            break
        # Another sync of this connection is running, so its result will do, good or bad.
        if now >= give_up_at:
            return connection
        await clock.sleep(0.5)

    if result.connection is None:
        raise HTTPException(404, f"{kind.this} was disconnected")
    if result.error and not result.connection["needs_reconnect"]:
        raise HTTPException(502, result.error)
    return result.connection
