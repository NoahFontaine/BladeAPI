from operator import itemgetter
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response

from .auth import DB, Config, CurrentUser, can_see_squad, resolve_scope
from .db import MEMBER, insert_once, object_id
from .kinds import FITNESS
from .models import Owner, Scope, WorkoutIn, WorkoutOut

router = APIRouter(prefix="/workouts", tags=["workouts"])


SHARED = {"shared": True}
NOT_SYNCED = {"type": None, "intensity": None, "notes": None}


def visible(connection: dict) -> list[dict]:
    """The synced workouts that their owner has not hidden."""
    return [w for w in connection["workouts"] if w["_id"] not in connection["hidden"]]


def workout_out(workout: dict, owner_name: str) -> WorkoutOut:
    return WorkoutOut(**workout, id=str(workout["_id"]), user=Owner(id=str(workout["user_id"]), name=owner_name))


@router.get("")
async def list_workouts(
    request: Request,
    user: CurrentUser,
    db: DB,
    settings: Config,
    scope: Scope = "me",
    squad: str | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
) -> list[WorkoutOut]:
    match resolve_scope(user, scope, squad, settings):
        case "all", _:
            owners, query, synced = MEMBER, {}, SHARED
        case "squad", squad:
            owners, query, synced = MEMBER, {"squad": squad}, SHARED
        case _:
            owners, query, synced = {"_id": user["_id"]}, {}, {}
    people = {owner["_id"]: owner async for owner in db.users.find(owners, {"name": 1, "squad": 1})}
    query["user_id"] = {"$in": list(people)}
    workouts = await db.workouts.find(query).sort([("date", -1), ("_id", -1)]).limit(limit).to_list()
    # Synced ones belong to the squad their owner is in now.
    in_view = [i for i, person in people.items() if query.get("squad") in (None, person["squad"])]
    synced = synced | FITNESS.fresh(request.app.state.clock.now()) | {"user_id": {"$in": in_view}}
    async for connection in db.fitness_connections.find(synced, {"refresh_token": 0}):
        of_owner = {"user_id": connection["user_id"], "squad": people[connection["user_id"]]["squad"]}
        workouts += [NOT_SYNCED | w | of_owner | {"source": connection["provider"]} for w in visible(connection)]
    workouts.sort(key=itemgetter("date"), reverse=True)  # keeps the order within a day
    return [workout_out(w, people[w["user_id"]]["name"]) for w in workouts[:limit]]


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
        # Only its owner learns that a synced workout exists.
        mine = {"user_id": user["_id"], "workouts._id": object_id(workout_id)}
        if await db.fitness_connections.count_documents(mine):
            raise HTTPException(403, "This workout is synced, so it cannot be deleted here. Hide it instead")
        raise HTTPException(404, "Workout not found")
    if workout["user_id"] != user["_id"]:
        owner = await db.users.find_one(MEMBER | {"_id": workout["user_id"]})
        if owner and can_see_squad(user, workout["squad"], settings):
            raise HTTPException(403, "You can only delete your own workouts")
        raise HTTPException(404, "Workout not found")
    await db.workouts.delete_one({"_id": workout["_id"]})
