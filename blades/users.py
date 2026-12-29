from bson import ObjectId
from fastapi import APIRouter, HTTPException, Request
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB, Claims, Coach, Config, CurrentUser, email_fields, is_coach, is_listed_coach
from .config import Settings
from .connections import delete_everything
from .db import MEMBER, object_id
from .models import NAME_LENGTH, MeIn, MePatch, RoleIn, UserOut

router = APIRouter(tags=["users"])


def user_out(user: dict, viewer: dict, settings: Settings) -> UserOut:
    private = user["_id"] == viewer["_id"] or is_coach(viewer, settings)
    return UserOut(
        id=str(user["_id"]),
        name=user["name"],
        email=user["email"] if private else None,
        email_verified=user["email_verified"] if private else None,
        squad=user["squad"],
        # Missing for people from before this field, and for new ones
        squad_chosen=user.get("squad_chosen", user["squad"] is not None) if user["_id"] == viewer["_id"] else None,
        role="coach" if is_coach(user, settings) else "athlete",
        member=user.get("member", False),
        photo_url=user["photo_url"],
    )


@router.put("/me")
async def put_me(claims: Claims, db: DB, settings: Config, body: MeIn | None = None) -> UserOut:
    given = body.model_dump(exclude_none=True) if body else {}
    email = claims.get("email")
    names = (claims.get("name"), (email or "").split("@")[0], "Rower")
    photo = claims.get("picture") or ""
    defaults = {
        "name": next(cut for name in names if (cut := (name or "").strip()[:NAME_LENGTH].strip())),
        # People can set any text as their photo in Firebase
        "photo_url": photo if photo.startswith(("https://", "http://")) else None,
        "squad": None,
        "promoted": False,
        "member": False,
    }
    changes = email_fields(claims) | given
    if is_listed_coach(changes, settings):
        changes["member"] = True
    update = {
        "$set": changes,
        "$setOnInsert": {k: v for k, v in defaults.items() if k not in changes},
    }

    async def upsert() -> dict:
        return await db.users.find_one_and_update(
            {"firebase_uid": claims["sub"]}, update, upsert=True, return_document=ReturnDocument.AFTER
        )

    try:
        user = await upsert()
    except DuplicateKeyError:  # a simultaneous first login won the race, so this is now an update
        user = await upsert()
    return user_out(user, user, settings)


@router.get("/me")
async def get_me(user: CurrentUser, settings: Config) -> UserOut:
    return user_out(user, user, settings)


@router.patch("/me")
async def patch_me(body: MePatch, user: CurrentUser, db: DB, settings: Config) -> UserOut:
    changes = body.model_dump(exclude_unset=True)
    if "squad" in changes and user.get("member"):
        changes["squad_chosen"] = True  # None is an answer too
    if changes:
        me = {"_id": user["_id"]}
        if changes.get("squad") is not None:
            me |= MEMBER  # in the update itself, so it cannot undo a removal happening right now
        if not (await db.users.update_one(me, {"$set": changes})).matched_count:
            raise HTTPException(403, "Enter your club's invite code first")
    user |= changes
    return user_out(user, user, settings)


@router.get("/users")
async def list_users(user: CurrentUser, db: DB, settings: Config) -> list[UserOut]:
    query = dict(MEMBER)
    if not is_coach(user, settings):
        visible = [{"_id": user["_id"]}]
        if user["squad"] is not None:
            visible.append({"squad": user["squad"]})
        query["$or"] = visible
    return [user_out(u, user, settings) async for u in db.users.find(query).sort([("name", 1), ("_id", 1)])]


@router.patch("/users/{user_id}/role")
async def set_role(user_id: str, body: RoleIn, coach: Coach, db: DB, settings: Config) -> UserOut:
    promote = body.role == "coach"
    target_id = object_id(user_id)
    if target_id == coach["_id"] and not promote:
        raise HTTPException(403, "You cannot demote yourself")
    target = await find_member(target_id, db)
    if not promote and is_listed_coach(target, settings):
        raise HTTPException(409, "This coach is set in COACH_EMAILS and has to be removed there")
    return user_out(await update_member(target_id, {"promoted": promote}, db), coach, settings)


@router.delete("/users/{user_id}/membership", status_code=204)
async def remove_member(user_id: str, coach: Coach, request: Request, db: DB, settings: Config) -> None:
    target_id = object_id(user_id)
    if target_id == coach["_id"]:
        raise HTTPException(409, "You cannot remove yourself")
    if is_listed_coach(await find_member(target_id, db), settings):
        raise HTTPException(409, "This coach is set in COACH_EMAILS and has to be removed there")
    # In this order: connecting an account checks membership after it saves (see connections.py),
    # so either it notices the removal or its connection is deleted here.
    await update_member(target_id, {"member": False, "promoted": False, "squad": None, "squad_chosen": False}, db)
    await delete_everything(request, db, target_id)


async def find_member(user_id: ObjectId, db: DB) -> dict:
    member = await db.users.find_one(MEMBER | {"_id": user_id})
    if member is None:
        raise HTTPException(404, "There is no member with this id")
    return member


async def update_member(user_id: ObjectId, changes: dict, db: DB) -> dict:
    member = await db.users.find_one_and_update(
        MEMBER | {"_id": user_id}, {"$set": changes}, return_document=ReturnDocument.AFTER
    )
    if member is None:
        raise HTTPException(404, "There is no member with this id")
    return member
