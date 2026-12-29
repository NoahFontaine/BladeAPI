"""FastAPI dependencies: who is calling, and what they may see."""

from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.asynchronous.database import AsyncDatabase

from .config import Settings
from .models import SQUADS
from .tokens import KeysUnavailable

bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> AsyncDatabase:
    return request.app.state.db


Config = Annotated[Settings, Depends(get_settings)]
DB = Annotated[AsyncDatabase, Depends(get_db)]


async def get_claims(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
) -> dict:
    unauthorized = {"WWW-Authenticate": "Bearer"}
    if credentials is None:
        raise HTTPException(401, "Sign in first", unauthorized)
    try:
        return await request.app.state.verifier.verify(credentials.credentials)
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Your sign-in is invalid or has expired", unauthorized) from None
    except KeysUnavailable:
        raise HTTPException(503, "Sign-in cannot be checked right now, try again shortly") from None


Claims = Annotated[dict, Depends(get_claims)]


async def get_current_user(claims: Claims, db: DB) -> dict:
    user = await db.users.find_one({"firebase_uid": claims["sub"]})
    if user is None:
        raise HTTPException(404, "No profile yet, call PUT /me first")
    # The token is newer than what we stored at the last PUT /me.
    return user | email_fields(claims)


CurrentUser = Annotated[dict, Depends(get_current_user)]


def email_fields(claims: dict) -> dict:
    return {"email": claims.get("email"), "email_verified": claims.get("email_verified") is True}


def is_listed_coach(user: dict, settings: Settings) -> bool:
    return bool(user["email_verified"] and user["email"] and user["email"].lower() in settings.coach_emails)


def is_coach(user: dict, settings: Settings) -> bool:
    return user["promoted"] or is_listed_coach(user, settings)


def can_see_squad(user: dict, squad: str | None, settings: Settings) -> bool:
    return is_coach(user, settings) or (squad is not None and squad == user["squad"])


def scope_filter(user: dict, scope: str, squad: str | None, settings: Settings) -> dict:
    """MongoDB filter for the documents a list request may return.

    Works on any collection whose documents have `user_id` and `squad`.
    """
    coach = is_coach(user, settings)
    if scope == "all":
        if not coach:
            raise HTTPException(403, "Only coaches can see everyone")
        return {"user_id": {"$exists": True}}
    if scope == "squad":
        if coach and squad is not None:
            if squad not in SQUADS:
                raise HTTPException(400, "Unknown squad")
        else:
            squad = user["squad"]
        if squad is not None:
            return {"user_id": {"$exists": True}, "squad": squad}
    return {"user_id": user["_id"]}
