"""Connecting an outside calendar and copying its busy times into Blades."""

from fastapi import APIRouter, Request
from pydantic import BaseModel

from .auth import DB, CurrentUser
from .connections import CompleteIn, ConnectOut, finish_connecting, start_connecting, status, sync_now
from .db import delete_connections
from .kinds import CALENDARS
from .models import ProviderName

router = APIRouter(prefix="/calendar", tags=["calendar"])


class ConnectionOut(BaseModel):
    provider: ProviderName
    configured: bool
    connected: bool
    needs_reconnect: bool
    last_synced_at: str | None
    last_error: str | None


@router.get("/connections")
async def list_connections(request: Request, user: CurrentUser, db: DB) -> list[ConnectionOut]:
    connections = {c["provider"]: c async for c in db.calendar_connections.find({"user_id": user["_id"]}, {"busy": 0})}
    providers = request.app.state.providers
    return [ConnectionOut(**status(name, name in providers, connections.get(name))) for name in CALENDARS.providers]


@router.post("/{provider}/connect")
async def connect(provider: ProviderName, request: Request, user: CurrentUser, db: DB) -> ConnectOut:
    return await start_connecting(provider, request, user, db)


@router.post("/{provider}/complete")
async def complete(
    provider: ProviderName, body: CompleteIn, request: Request, user: CurrentUser, db: DB
) -> ConnectionOut:
    return ConnectionOut(**status(provider, True, await finish_connecting(provider, body, request, user, db)))


@router.post("/{provider}/sync")
async def sync(provider: ProviderName, request: Request, user: CurrentUser, db: DB) -> ConnectionOut:
    return ConnectionOut(**status(provider, True, await sync_now(provider, request, user, db)))


@router.delete("/{provider}", status_code=204)
async def disconnect(provider: ProviderName, user: CurrentUser, db: DB) -> None:
    await delete_connections(db, {"user_id": user["_id"], "provider": provider})
