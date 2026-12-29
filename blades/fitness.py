"""Connecting WHOOP, sharing the workouts that come from it, and hiding single ones."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

from .auth import DB, CurrentUser
from .connections import (
    CompleteIn,
    ConnectOut,
    delete_fitness,
    finish_connecting,
    start_connecting,
    status,
    sync_now,
)
from .db import object_id
from .kinds import FITNESS
from .models import FitnessProviderName

router = APIRouter(prefix="/fitness", tags=["fitness"])


class FitnessConnectionOut(BaseModel):
    provider: FitnessProviderName
    configured: bool
    connected: bool
    needs_reconnect: bool
    last_synced_at: str | None
    last_error: str | None
    shared: bool


class SharedIn(BaseModel):
    shared: Annotated[bool, Field(strict=True)]


class HiddenWorkoutOut(BaseModel):
    id: str
    provider: FitnessProviderName
    date: str
    sport: str
    activity_name: str
    duration: int


def connection_out(name: str, request: Request, connection: dict | None) -> FitnessConnectionOut:
    shared = bool(connection and connection["shared"])
    return FitnessConnectionOut(**status(name, name in request.app.state.providers, connection), shared=shared)


@router.get("/connections")
async def list_connections(request: Request, user: CurrentUser, db: DB) -> list[FitnessConnectionOut]:
    found = db.fitness_connections.find({"user_id": user["_id"]}, {"workouts": 0})
    connections = {c["provider"]: c async for c in found}
    return [connection_out(name, request, connections.get(name)) for name in FITNESS.providers]


# Before the routes with {provider}, which would match these paths too
@router.get("/hidden-workouts")
async def list_hidden_workouts(request: Request, user: CurrentUser, db: DB) -> list[HiddenWorkoutOut]:
    fresh = FITNESS.fresh(request.app.state.clock.now())
    hidden = [
        HiddenWorkoutOut(**workout, id=str(workout["_id"]), provider=connection["provider"])
        async for connection in db.fitness_connections.find(fresh | {"user_id": user["_id"]}, {"refresh_token": 0})
        for workout in connection["workouts"]
        if workout["_id"] in connection["hidden"]
    ]
    return sorted(hidden, key=lambda workout: workout.date, reverse=True)


@router.put("/hidden-workouts/{workout_id}", status_code=204)
async def hide_workout(workout_id: str, user: CurrentUser, db: DB) -> None:
    workout = object_id(workout_id)
    mine = {"user_id": user["_id"], "workouts._id": workout}
    if not (await db.fitness_connections.update_one(mine, {"$addToSet": {"hidden": workout}})).matched_count:
        raise HTTPException(404, "Workout not found")


@router.delete("/hidden-workouts/{workout_id}", status_code=204)
async def show_workout_again(workout_id: str, user: CurrentUser, db: DB) -> None:
    workout = object_id(workout_id)
    mine = {"user_id": user["_id"], "$or": [{"hidden": workout}, {"workouts._id": workout}]}
    if not (await db.fitness_connections.update_one(mine, {"$pull": {"hidden": workout}})).matched_count:
        raise HTTPException(404, "Workout not found")


@router.post("/{provider}/connect")
async def connect(provider: FitnessProviderName, request: Request, user: CurrentUser, db: DB) -> ConnectOut:
    return await start_connecting(provider, request, user, db)


@router.post("/{provider}/complete")
async def complete(
    provider: FitnessProviderName, body: CompleteIn, request: Request, user: CurrentUser, db: DB
) -> FitnessConnectionOut:
    return connection_out(provider, request, await finish_connecting(provider, body, request, user, db))


@router.post("/{provider}/sync")
async def sync(provider: FitnessProviderName, request: Request, user: CurrentUser, db: DB) -> FitnessConnectionOut:
    return connection_out(provider, request, await sync_now(provider, request, user, db))


@router.patch("/{provider}")
async def set_shared(
    provider: FitnessProviderName, body: SharedIn, request: Request, user: CurrentUser, db: DB
) -> FitnessConnectionOut:
    connection = await db.fitness_connections.find_one_and_update(
        {"user_id": user["_id"], "provider": provider},
        {"$set": {"shared": body.shared}},
        projection={"workouts": 0},
        return_document=ReturnDocument.AFTER,
    )
    if connection is None:
        raise HTTPException(404, "WHOOP is not connected")
    return connection_out(provider, request, connection)


@router.delete("/{provider}", status_code=204)
async def disconnect(provider: FitnessProviderName, request: Request, user: CurrentUser, db: DB) -> None:
    await delete_fitness(request, db, {"user_id": user["_id"], "provider": provider})
