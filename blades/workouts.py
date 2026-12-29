from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response

from .auth import DB, Config, CurrentUser, can_see_squad, resolve_scope
from .db import MEMBER, insert_once, object_id
from .models import Owner, Scope, WorkoutIn, WorkoutOut

router = APIRouter(prefix="/workouts", tags=["workouts"])


def workout_out(workout: dict, owner_name: str) -> WorkoutOut:
    return WorkoutOut(**workout, id=str(workout["_id"]), user=Owner(id=str(workout["user_id"]), name=owner_name))


@router.get("")
async def list_workouts(
    user: CurrentUser,
    db: DB,
    settings: Config,
    scope: Scope = "me",
    squad: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
) -> list[WorkoutOut]:
    match resolve_scope(user, scope, squad, settings):
        case "all", _:
            owners, query = MEMBER, {}
        case "squad", squad:
            owners, query = MEMBER, {"squad": squad}
        case _:
            owners, query = {"_id": user["_id"]}, {}
    names = {owner["_id"]: owner["name"] async for owner in db.users.find(owners, {"name": 1})}
    query["user_id"] = {"$in": list(names)}
    workouts = await db.workouts.find(query).sort([("date", -1), ("_id", -1)]).limit(limit).to_list()
    return [workout_out(w, names[w["user_id"]]) for w in workouts]


@router.post("", status_code=201)
async def create_workout(body: WorkoutIn, user: CurrentUser, db: DB, response: Response) -> WorkoutOut:
    workout = body.model_dump() | {"user_id": user["_id"], "squad": user["squad"]}
    workout, created = await insert_once(db.workouts, workout)
    if not created:
        response.status_code = 200
    return workout_out(workout, user["name"])


@router.delete("/{workout_id}", status_code=204)
async def delete_workout(workout_id: str, user: CurrentUser, db: DB, settings: Config) -> None:
    workout = await db.workouts.find_one({"_id": object_id(workout_id), "user_id": {"$exists": True}})
    if workout is None:
        raise HTTPException(404, "Workout not found")
    if workout["user_id"] != user["_id"]:
        owner = await db.users.find_one(MEMBER | {"_id": workout["user_id"]})
        if owner and can_see_squad(user, workout["squad"], settings):
            raise HTTPException(403, "You can only delete your own workouts")
        raise HTTPException(404, "Workout not found")
    await db.workouts.delete_one({"_id": workout["_id"]})
