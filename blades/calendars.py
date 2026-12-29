"""Connecting an outside calendar and copying its busy times into Blades.

A connection is one document in `calendar_connections`: the encrypted refresh token, the sync
status, and the synced busy times in `busy`. A sync therefore swaps all of them in one atomic
write: it cannot half-finish, duplicate, or outlive a disconnect. The syncing itself is in sync.py.
"""

import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Annotated, Literal

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, StringConstraints
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB, Config, CurrentUser
from .config import Settings
from .db import MEMBER
from .events import time_out
from .providers import AccessRevoked, ConsentRequired, Provider, ProviderError, Tokens
from .sync import INTERVAL, encrypt

router = APIRouter(prefix="/calendar", tags=["calendar"])

ProviderName = Literal["google", "outlook"]
STATE_LIFETIME = timedelta(minutes=10)
SYNC_GAP = timedelta(seconds=60)
MAX_WAIT = timedelta(seconds=30)  # for another sync of the same calendar
FAILURE_PAUSE = timedelta(seconds=15)
EXCHANGE_TIMEOUT = 15  # seconds


class ConnectionOut(BaseModel):
    provider: ProviderName
    configured: bool
    connected: bool
    needs_reconnect: bool
    last_synced_at: str | None
    last_error: str | None


class ConnectOut(BaseModel):
    connect_url: str


class CompleteIn(BaseModel):
    code: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    state: Annotated[str, StringConstraints(min_length=1, max_length=512)]


def connection_out(name: str, configured: bool, connection: dict | None) -> ConnectionOut:
    found = connection or {}
    synced_at = found.get("last_synced_at")
    return ConnectionOut(
        provider=name,
        configured=configured,
        connected=connection is not None,
        needs_reconnect=found.get("needs_reconnect", False),
        last_synced_at=synced_at and time_out(synced_at, all_day=False),
        last_error=found.get("last_error"),
    )


def get_provider(request: Request, name: str) -> Provider:
    provider = request.app.state.providers.get(name)
    if provider is None:
        raise HTTPException(503, f"{name.title()} calendars are not set up yet")
    return provider


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


@router.get("/connections")
async def list_connections(request: Request, user: CurrentUser, db: DB) -> list[ConnectionOut]:
    connections = {c["provider"]: c async for c in db.calendar_connections.find({"user_id": user["_id"]}, {"busy": 0})}
    providers = request.app.state.providers
    return [connection_out(name, name in providers, connections.get(name)) for name in ("google", "outlook")]


@router.post("/{provider}/connect")
async def connect(provider: ProviderName, request: Request, user: CurrentUser, db: DB) -> ConnectOut:
    calendar = get_provider(request, provider)
    state = secrets.token_urlsafe(32)
    await db.calendar_states.insert_one(
        {
            "_id": hash_state(state),
            "user_id": user["_id"],
            "provider": provider,
            "expires_at": request.app.state.clock.now() + STATE_LIFETIME,
        }
    )
    return ConnectOut(connect_url=calendar.connect_url(state))


@router.post("/{provider}/complete")
async def complete(
    provider: ProviderName, body: CompleteIn, request: Request, user: CurrentUser, db: DB, settings: Config
) -> ConnectionOut:
    calendar, now = get_provider(request, provider), request.app.state.clock.now()
    state = await db.calendar_states.find_one_and_delete(
        {
            "_id": hash_state(body.state),
            "user_id": user["_id"],
            "provider": provider,
            "expires_at": {"$gt": now},
        }
    )
    if state is None:
        raise HTTPException(400, "This calendar link has expired or was already used. Connect again")
    try:
        async with asyncio.timeout(EXCHANGE_TIMEOUT):
            tokens = await calendar.exchange(body.code)
    except ConsentRequired as error:
        raise HTTPException(502, str(error)) from None
    except AccessRevoked:
        raise HTTPException(400, "This calendar link has expired or was already used. Connect again") from None
    except ProviderError as error:
        raise HTTPException(502, str(error)) from None
    except TimeoutError:
        raise HTTPException(502, "The calendar took too long to answer. Connect again") from None

    connection = await save_connection(db, settings, user["_id"], provider, tokens, now)
    if not await db.users.count_documents(MEMBER | {"_id": user["_id"]}):  # removed by a coach meanwhile
        await db.calendar_connections.delete_many({"user_id": user["_id"]})
        raise HTTPException(403, "You are no longer a member of this club")
    # The calendar is connected now, so a failed first sync is reported in last_error, not as a failed request.
    result = await request.app.state.syncer.run(connection, tokens)
    return connection_out(provider, True, result.connection if result else connection)


async def save_connection(
    db: DB, settings: Settings, user_id: ObjectId, provider: str, tokens: Tokens, now: datetime
) -> dict:
    update = {
        "$set": {
            "refresh_token": encrypt(settings, tokens.refresh),
            "grant": ObjectId(),  # tells syncs that started before a reconnect to give up
            "needs_reconnect": False,
            "last_error": None,
            "last_failed_at": None,
            "failures": 0,
            "blocked_until": None,
            "next_sync_at": now + INTERVAL,  # the first sync follows right away and sets it again
            "lease": None,
            "lease_until": None,
        },
        "$setOnInsert": {"last_synced_at": None, "busy": []},
    }

    async def upsert() -> dict:
        return await db.calendar_connections.find_one_and_update(
            {"user_id": user_id, "provider": provider}, update, upsert=True, return_document=ReturnDocument.AFTER
        )

    try:
        return await upsert()
    except DuplicateKeyError:  # two tabs connected at once
        return await upsert()


@router.post("/{provider}/sync")
async def sync_now(provider: ProviderName, request: Request, user: CurrentUser, db: DB) -> ConnectionOut:
    get_provider(request, provider)
    syncer, clock = request.app.state.syncer, request.app.state.clock
    give_up_at = clock.now() + MAX_WAIT
    while True:
        connection = await db.calendar_connections.find_one(
            {"user_id": user["_id"], "provider": provider}, {"busy": 0}
        )
        if connection is None:
            raise HTTPException(404, "This calendar is not connected")
        now, synced_at = clock.now(), connection["last_synced_at"]
        recent = synced_at is not None and now - synced_at < SYNC_GAP and not connection["last_error"]
        if recent or connection["needs_reconnect"]:
            return connection_out(provider, True, connection)
        blocked_until = connection.get("blocked_until")
        if blocked_until and now < blocked_until:  # the provider asked us to wait
            raise HTTPException(502, connection["last_error"])
        # Not again right after a failure. This is also how requests that waited learn that the sync failed.
        failed_at = connection.get("last_failed_at")
        if failed_at and now - failed_at < FAILURE_PAUSE:
            raise HTTPException(502, connection["last_error"])

        if result := await syncer.run(connection):
            break
        # Another sync of this calendar is running, so its result will do, good or bad.
        if now >= give_up_at:
            return connection_out(provider, True, connection)
        await clock.sleep(0.5)

    if result.connection is None:
        raise HTTPException(404, "This calendar was disconnected")
    if result.error and not result.connection["needs_reconnect"]:
        raise HTTPException(502, result.error)
    return connection_out(provider, True, result.connection)


@router.delete("/{provider}", status_code=204)
async def disconnect(provider: ProviderName, user: CurrentUser, db: DB) -> None:
    await db.calendar_connections.delete_one({"user_id": user["_id"], "provider": provider})
