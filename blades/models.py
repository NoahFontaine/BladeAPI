import re
from datetime import UTC, date, datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    PlainSerializer,
    StringConstraints,
    model_validator,
)

Squad = Literal["M1", "M2", "M3", "M4", "W1", "W2", "W3", "W4"]
SQUADS = get_args(Squad)
Role = Literal["athlete", "coach"]
Scope = Literal["me", "squad", "all"]
ProviderName = Literal["google", "outlook"]
FitnessProviderName = Literal["whoop"]
WorkoutSource = Literal["manual", "whoop"]

NAME_LENGTH = 100


def _iso_date(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("must be YYYY-MM-DD")
    date.fromisoformat(value)
    return value


def parse_instant(value: str) -> datetime:
    """An ISO 8601 date and time, which must have an offset. Keeps that offset."""
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("must have a time and an offset, such as 2026-01-31T09:00:00Z")
    try:
        instant.astimezone(UTC)
    except OverflowError:
        raise ValueError("is out of range") from None
    return instant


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
    squad_chosen: bool | None
    role: Role
    member: bool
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
    type: Label | None
    source: WorkoutSource = "manual"
    activity_name: str | None = None
    id: str
    user: Owner
    squad: Squad | None


TITLE_LENGTH = 200
NOTES_LENGTH = 5000
BUSY = "Busy"


def time_out(value: datetime, all_day: bool) -> str:
    return value.date().isoformat() if all_day else value.isoformat().replace("+00:00", "Z")


class Times(BaseModel):
    start: str
    end: str
    all_day: Annotated[bool, Field(strict=True)]

    @model_validator(mode="after")
    def _check_times(self):
        start, end = self.times()
        if end <= start:
            raise ValueError("end must be after start")
        return self

    def times(self) -> tuple[datetime, datetime]:
        """Start and end as stored: UTC, with all-day dates as midnight UTC."""
        if self.all_day:
            return tuple(datetime.fromisoformat(_iso_date(v)).replace(tzinfo=UTC) for v in (self.start, self.end))
        # MongoDB keeps milliseconds
        times = (parse_instant(v).astimezone(UTC) for v in (self.start, self.end))
        return tuple(t.replace(microsecond=t.microsecond // 1000 * 1000) for t in times)


class EventIn(Times):
    title: Annotated[Annotated[str, StringConstraints(max_length=TITLE_LENGTH)] | None, BlankAsNone] = None
    notes: Annotated[str, StringConstraints(max_length=NOTES_LENGTH)] | None = None

    def stored(self) -> dict:
        start, end = self.times()
        title = self.title.strip() if self.title else BUSY
        return {"title": title, "notes": self.notes, "start": start, "end": end, "all_day": self.all_day}


class EventCreate(EventIn):
    client_id: ClientId | None = None


def _cut_to(length: int):
    return BeforeValidator(lambda value: value[:length] if isinstance(value, str) else value)


class ImportedEvent(EventIn):
    """Calendar files can hold very long texts. They are cut, so that one event cannot fail a whole import."""

    uid: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    title: Annotated[str | None, BlankAsNone, _cut_to(TITLE_LENGTH)] = None
    notes: Annotated[str | None, _cut_to(NOTES_LENGTH)] = None


class ImportIn(BaseModel):
    events: Annotated[list[ImportedEvent], Field(max_length=1000)]


class ImportOut(BaseModel):
    imported: int
    updated: int


Source = Literal["manual", "import", "google", "outlook"]


class EventOut(BaseModel):
    id: str
    user: Owner
    title: str
    notes: str | None
    start: str
    end: str
    all_day: bool
    source: Source
    editable: bool
