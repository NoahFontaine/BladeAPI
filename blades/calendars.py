"""Connecting an outside calendar and copying its busy times into Blades.

A connection is one document in `calendar_connections`: the encrypted refresh token, the sync
status, and the synced busy times in `busy`. A sync therefore swaps all of them in one atomic
write: it cannot half-finish, duplicate, or outlive a disconnect.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from bson import ObjectId
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, StringConstraints
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB, Config, CurrentUser
from .config import Settings
from .db import MEMBER
from .events import time_out
from .providers import AccessRevoked, Provider, ProviderError, Tokens

router = APIRouter(prefix="/calendar", tags=["calendar"])

ProviderName = Literal["google", "outlook"]
STATE_LIFETIME = timedelta(minutes=10)
SYNC_GAP = timedelta(seconds=60)
DAYS_BACK, DAYS_AHEAD = timedelta(days=7), timedelta(days=60)
RECONNECT = "Access to this calendar has ended. Connect it again"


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
            "expires_at": datetime.now(UTC) + STATE_LIFETIME,
        }
    )
    return ConnectOut(connect_url=calendar.connect_url(state))


@router.post("/{provider}/complete")
async def complete(
    provider: ProviderName, body: CompleteIn, request: Request, user: CurrentUser, db: DB, settings: Config
) -> ConnectionOut:
    calendar = get_provider(request, provider)
    state = await db.calendar_states.find_one_and_delete(
        {
            "_id": hash_state(body.state),
            "user_id": user["_id"],
            "provider": provider,
            "expires_at": {"$gt": datetime.now(UTC)},
        }
    )
    if state is None:
        raise HTTPException(400, "This calendar link has expired or was already used. Connect again")
    try:
        tokens = await calendar.exchange(body.code)
    except AccessRevoked:
        raise HTTPException(400, "This calendar link has expired or was already used. Connect again") from None
    except ProviderError as error:
        raise HTTPException(502, str(error)) from None

    connection = await save_connection(db, settings, user["_id"], provider, tokens)
    if not await db.users.count_documents(MEMBER | {"_id": user["_id"]}):  # removed by a coach meanwhile
        await db.calendar_connections.delete_many({"user_id": user["_id"]})
        raise HTTPException(403, "You are no longer a member of this club")
    # The calendar is connected now, so a failed first sync is reported in last_error, not as a failed request.
    connection, _ = await sync(db, settings, calendar, connection, tokens)
    return connection_out(provider, True, connection)


async def save_connection(db: DB, settings: Settings, user_id: ObjectId, provider: str, tokens: Tokens) -> dict:
    update = {
        "$set": {
            "refresh_token": encrypt(settings, tokens.refresh),
            "grant": ObjectId(),  # tells syncs that started before a reconnect to give up
            "needs_reconnect": False,
            "last_error": None,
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
async def sync_now(
    provider: ProviderName, request: Request, user: CurrentUser, db: DB, settings: Config
) -> ConnectionOut:
    calendar = get_provider(request, provider)
    connection = await db.calendar_connections.find_one({"user_id": user["_id"], "provider": provider}, {"busy": 0})
    if connection is None:
        raise HTTPException(404, "This calendar is not connected")
    synced_at = connection["last_synced_at"]
    recent = synced_at is not None and datetime.now(UTC) - synced_at < SYNC_GAP and not connection["last_error"]
    if recent or connection["needs_reconnect"]:
        return connection_out(provider, True, connection)

    connection, error = await sync(db, settings, calendar, connection)
    if connection is None:
        raise HTTPException(404, "This calendar was disconnected")
    if error and not connection["needs_reconnect"]:
        raise HTTPException(502, error)
    return connection_out(provider, True, connection)


@router.delete("/{provider}", status_code=204)
async def disconnect(provider: ProviderName, user: CurrentUser, db: DB) -> None:
    await db.calendar_connections.delete_one({"user_id": user["_id"], "provider": provider})


async def sync(
    db: DB, settings: Settings, calendar: Provider, connection: dict, tokens: Tokens | None = None
) -> tuple[dict | None, str | None]:
    """Fetch the busy times and store them. Returns the current connection (None if disconnected) and any error.

    If the user disconnected or reconnected meanwhile, nothing is stored and there is no error to report.

    `tokens` are the ones just received while connecting; otherwise the stored refresh token is used.
    """

    async def save(changes: dict, error: str | None = None) -> tuple[dict | None, str | None]:
        saved = await db.calendar_connections.find_one_and_update(
            {"_id": connection["_id"], "grant": connection["grant"]},
            {"$set": changes},
            projection={"busy": 0},
            return_document=ReturnDocument.AFTER,
        )
        if saved:
            return saved, error
        key = {"user_id": connection["user_id"], "provider": connection["provider"]}
        return await db.calendar_connections.find_one(key, {"busy": 0}), None

    try:
        if tokens is None:
            tokens = await calendar.refresh(decrypt(settings, connection["refresh_token"]))
            if tokens.refresh:  # some providers replace it on every use
                await save({"refresh_token": encrypt(settings, tokens.refresh)})
        now = datetime.now(UTC)
        blocks = await calendar.busy(tokens.access, now - DAYS_BACK, now + DAYS_AHEAD)
    except AccessRevoked:
        return await save({"needs_reconnect": True, "last_error": RECONNECT}, RECONNECT)
    except ProviderError as error:
        return await save({"last_error": str(error)}, str(error))

    busy = [{"_id": ObjectId(), "start": start, "end": end} for start, end in blocks]
    return await save({"busy": busy, "last_synced_at": now, "last_error": None, "needs_reconnect": False})


def encrypt(settings: Settings, token: str) -> str:
    return Fernet(settings.token_encryption_key).encrypt(token.encode()).decode()


def decrypt(settings: Settings, token: str) -> str:
    try:
        return Fernet(settings.token_encryption_key).decrypt(token.encode()).decode()
    except InvalidToken:  # the key was changed
        raise AccessRevoked from None
