"""FastAPI dependencies: who is calling, and what they may see."""

from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pymongo.asynchronous.database import AsyncDatabase

from .config import Settings
from .models import SQUADS, Scope
from .tokens import KeysUnavailable

bearer = HTTPBearer(auto_error=False)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(request: Request) -> AsyncDatabase:
    return request.app.state.db


Config = Annotated[Settings, Depends(get_settings)]
DB = Annotated[AsyncDatabase, Depends(get_db)]


async def verify_token(request: Request, credentials: HTTPAuthorizationCredentials | None) -> dict:
    unauthorized = {"WWW-Authenticate": "Bearer"}
    if credentials is None:
        raise HTTPException(401, "Sign in first", unauthorized)
    try:
        return await request.app.state.verifier.verify(credentials.credentials)
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Your sign-in is invalid or has expired", unauthorized) from None
    except KeysUnavailable:
        raise HTTPException(503, "Sign-in cannot be checked right now, try again shortly") from None


# Everything not named here is for club members only, including routes added later.
PUBLIC = {("GET", "/"), ("GET", "/health"), ("GET", "/ready")}
BEFORE_PROFILE = {("PUT", "/me")}
BEFORE_JOINING = {("GET", "/me"), ("PATCH", "/me"), ("POST", "/join")}


async def guard(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    db: DB,
    settings: Config,
) -> None:
    """Runs before every route (see app.py) and fills request.state.claims and request.state.user."""
    route = (request.method, request.scope["route"].path)
    if route in PUBLIC:
        return
    claims = request.state.claims = await verify_token(request, credentials)
    if route in BEFORE_PROFILE:
        return
    user = await db.users.find_one({"firebase_uid": claims["sub"]})
    if user is None:
        raise HTTPException(404, "No profile yet, call PUT /me first")
    # The token is newer than what we stored at the last PUT /me.
    user |= email_fields(claims)
    if not user.get("member"):
        if is_listed_coach(user, settings):  # listed or verified since the last PUT /me
            await db.users.update_one({"_id": user["_id"]}, {"$set": {"member": True}})
            user["member"] = True
        elif route not in BEFORE_JOINING:
            raise HTTPException(403, "Enter your club's invite code first")
    request.state.user = user


def get_claims(request: Request, _: Annotated[None, Depends(guard)]) -> dict:
    return request.state.claims


def get_current_user(request: Request, _: Annotated[None, Depends(guard)]) -> dict:
    return request.state.user


Claims = Annotated[dict, Depends(get_claims)]
CurrentUser = Annotated[dict, Depends(get_current_user)]


def require_coach(user: CurrentUser, settings: Config) -> dict:
    if not is_coach(user, settings):
        raise HTTPException(403, "Only coaches can do this")
    return user


Coach = Annotated[dict, Depends(require_coach)]


def email_fields(claims: dict) -> dict:
    return {"email": claims.get("email"), "email_verified": claims.get("email_verified") is True}


def is_listed_coach(user: dict, settings: Settings) -> bool:
    return bool(user["email_verified"] and user["email"] and user["email"].lower() in settings.coach_emails)


def is_coach(user: dict, settings: Settings) -> bool:
    return user["promoted"] or is_listed_coach(user, settings)


def can_see_squad(user: dict, squad: str | None, settings: Settings) -> bool:
    return is_coach(user, settings) or (squad is not None and squad == user["squad"])


def resolve_scope(user: dict, scope: Scope, squad: str | None, settings: Settings) -> tuple[Scope, str | None]:
    """What a list request may actually return: ("all", None), ("squad", <squad>) or ("me", None)."""
    coach = is_coach(user, settings)
    if scope == "all":
        if not coach:
            raise HTTPException(403, "Only coaches can see everyone")
        return "all", None
    if scope == "squad":
        if coach and squad is not None:
            if squad not in SQUADS:
                raise HTTPException(400, "Unknown squad")
            return "squad", squad
        if user["squad"] is not None:
            return "squad", user["squad"]
    return "me", None
