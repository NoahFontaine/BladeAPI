from fastapi import APIRouter, HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .auth import DB, Claims, Config, CurrentUser, email_fields, is_coach, is_listed_coach
from .config import Settings
from .db import OWNED_USER, object_id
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
        role="coach" if is_coach(user, settings) else "athlete",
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
    }
    update = {
        "$set": email_fields(claims) | given,
        "$setOnInsert": {k: v for k, v in defaults.items() if k not in given},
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
    if changes:
        await db.users.update_one({"_id": user["_id"]}, {"$set": changes})
    user |= changes
    return user_out(user, user, settings)


@router.get("/users")
async def list_users(user: CurrentUser, db: DB, settings: Config) -> list[UserOut]:
    query = dict(OWNED_USER)
    if not is_coach(user, settings):
        visible = [{"_id": user["_id"]}]
        if user["squad"] is not None:
            visible.append({"squad": user["squad"]})
        query["$or"] = visible
    return [user_out(u, user, settings) async for u in db.users.find(query).sort([("name", 1), ("_id", 1)])]


@router.patch("/users/{user_id}/role")
async def set_role(user_id: str, body: RoleIn, user: CurrentUser, db: DB, settings: Config) -> UserOut:
    if not is_coach(user, settings):
        raise HTTPException(403, "Only coaches can change roles")
    target_id = object_id(user_id)
    promote = body.role == "coach"
    if target_id == user["_id"] and not promote:
        raise HTTPException(403, "You cannot demote yourself")

    target = await db.users.find_one({"_id": target_id, **OWNED_USER})
    if target is None:
        raise HTTPException(404, "User not found")
    if not promote and is_listed_coach(target, settings):
        raise HTTPException(409, "This coach is set in COACH_EMAILS and has to be removed there")
    await db.users.update_one({"_id": target_id}, {"$set": {"promoted": promote}})
    return user_out(target | {"promoted": promote}, user, settings)
