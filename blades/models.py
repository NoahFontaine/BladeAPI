import re
from datetime import date
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, PlainSerializer, StringConstraints

Squad = Literal["M1", "M2", "M3", "M4", "W1", "W2", "W3", "W4"]
SQUADS = get_args(Squad)
Role = Literal["athlete", "coach"]
Scope = Literal["me", "squad", "all"]

NAME_LENGTH = 100


def _iso_date(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("must be YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def _blank_to_none(value):
    return None if isinstance(value, str) and not value.strip() else value


BlankAsNone = BeforeValidator(_blank_to_none)
IsoDate = Annotated[str, AfterValidator(_iso_date)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=NAME_LENGTH)]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
ClientId = Annotated[UUID, PlainSerializer(str)]
PhotoUrl = Annotated[str, StringConstraints(pattern=r"^https?://", max_length=2048)]


class MeIn(BaseModel):
    """Firebase profiles often have no name or photo, so null and "" mean "not given"."""

    name: Annotated[Name | None, BlankAsNone] = None
    photo_url: Annotated[PhotoUrl | None, BlankAsNone] = None


class MePatch(BaseModel):
    name: Name = ""  # the default is never used: only fields that were sent are saved
    squad: Squad | None = None


class RoleIn(BaseModel):
    role: Role


class UserOut(BaseModel):
    id: str
    name: str
    email: str | None
    email_verified: bool | None
    squad: Squad | None
    role: Role
    photo_url: str | None


class WorkoutFields(BaseModel):
    date: IsoDate
    sport: Label
    type: Label
    duration: Annotated[int, Field(strict=True, gt=0, le=100_000)]
    intensity: Annotated[Label | None, BlankAsNone] = None
    distance: Annotated[float, Field(strict=True, ge=0, le=100_000_000, allow_inf_nan=False)] | None = None
    notes: Annotated[str, StringConstraints(max_length=5000)] | None = None


class WorkoutIn(WorkoutFields):
    client_id: ClientId | None = None


class Owner(BaseModel):
    id: str
    name: str


class WorkoutOut(WorkoutFields):
    id: str
    user: Owner
    squad: Squad | None
