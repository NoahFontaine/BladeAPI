"""Busy times: entered by hand, imported from a file, or synced from a connected calendar.

Manual and imported events are documents in `events`. Synced ones live inside their
`calendar_connections` document (see calendars.py), so a sync can replace them in one step.
Times their owner has hidden (see hidden.py) are cut out of them on every read.
An event's squad is its owner's current squad, looked up on every read.
"""

from datetime import UTC, timedelta
from typing import Annotated, Any

from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from pydantic import AfterValidator, ValidationError
from pymongo import ReturnDocument, UpdateOne
from pymongo.errors import BulkWriteError

from .auth import DB, Config, CurrentUser, can_see_squad, resolve_scope
from .config import Settings
from .db import MEMBER, insert_once, object_id, random_id
from .hidden import hidden_by_connection, visible_pieces
from .models import (
    BUSY,
    EventCreate,
    EventIn,
    EventOut,
    ImportIn,
    ImportOut,
    Owner,
    Scope,
    parse_instant,
    time_out,
)

router = APIRouter(prefix="/events", tags=["events"])

MAX_RANGE = timedelta(days=100)
EDITABLE = ("manual", "import")
SYNCED = {"title": BUSY, "notes": None}  # nothing else is known about a synced event
DUPLICATE_KEY = 11000

Instant = Annotated[str, AfterValidator(parse_instant)]


def event_out(event: dict, owner_name: str, viewer: dict) -> EventOut:
    mine = event["user_id"] == viewer["_id"]
    return EventOut(
        id=str(event["_id"]),
        user=Owner(id=str(event["user_id"]), name=owner_name),
        title=event["title"] if mine else BUSY,
        notes=event["notes"] if mine else None,
        start=time_out(event["start"], event["all_day"]),
        end=time_out(event["end"], event["all_day"]),
        all_day=event["all_day"],
        source=event["source"],
        editable=mine and event["source"] in EDITABLE,
    )


@router.get("")
async def list_events(
    user: CurrentUser,
    db: DB,
    settings: Config,
    start: Annotated[Instant, Query(alias="from")],
    end: Annotated[Instant, Query(alias="to")],
    scope: Scope = "me",
    squad: str | None = None,
) -> list[EventOut]:
    if end <= start:
        raise HTTPException(400, "to must be after from")
    if end - start > MAX_RANGE:
        raise HTTPException(400, "The range can be at most 100 days")

    match resolve_scope(user, scope, squad, settings):
        case "all", _:
            owners = MEMBER
        case "squad", squad:
            owners = MEMBER | {"squad": squad}
        case _:
            owners = {"_id": user["_id"]}
    names = {owner["_id"]: owner["name"] async for owner in db.users.find(owners, {"name": 1})}
    owned = {"user_id": {"$in": list(names)}}

    # An all-day event has no time zone, so it is compared with the wall clock of the request's offset.
    local_start, local_end = start.replace(tzinfo=UTC), end.replace(tzinfo=UTC)
    overlaps = {
        "$or": [
            {"all_day": False, "start": {"$lt": end}, "end": {"$gt": start}},
            {"all_day": True, "start": {"$lt": local_end}, "end": {"$gt": local_start}},
        ]
    }
    events = await db.events.find(owned | overlaps).to_list()
    # Before the busy times: a disconnect deletes them in the other order, so nothing hidden can show in between.
    hidden = await hidden_by_connection(list(names), db)
    blocks = await db.calendar_connections.aggregate(
        [
            {"$match": owned},
            {"$unwind": "$busy"},
            {
                "$replaceWith": {
                    "$mergeObjects": ["$busy", {"user_id": "$user_id", "source": "$provider", "connection_id": "$_id"}]
                }
            },
            {"$match": overlaps},
        ]
    )
    synced = [SYNCED | block async for block in blocks]

    def in_range(event: dict) -> bool:
        first, last = (local_start, local_end) if event["all_day"] else (start, end)
        return event["start"] < last and event["end"] > first

    for block in synced:
        pieces = filter(in_range, visible_pieces(block, hidden.get(block["connection_id"], [])))
        if block["user_id"] != user["_id"]:
            # A new id every time, so nobody can follow someone else's event and notice that it was hidden.
            pieces = (piece | {"_id": random_id()} for piece in pieces)
        events += pieces
    events.sort(key=lambda e: (e["start"], e["_id"]))
    return [event_out(e, names[e["user_id"]], user) for e in events]


@router.post("", status_code=201)
async def create_event(body: EventCreate, user: CurrentUser, db: DB, response: Response) -> EventOut:
    client_id = str(body.client_id) if body.client_id else None
    event = body.stored() | {"user_id": user["_id"], "source": "manual", "client_id": client_id}
    event, created = await insert_once(db.events, event)
    if not created:
        response.status_code = 200
    return event_out(event, user["name"], user)


@router.post("/import")
async def import_events(body: ImportIn, user: CurrentUser, db: DB) -> ImportOut:
    by_uid = {event.uid: event.stored() for event in body.events}  # the last one wins
    if not by_uid:
        return ImportOut(imported=0, updated=0)
    writes = [
        UpdateOne(
            {"user_id": user["_id"], "uid": uid}, {"$set": event, "$setOnInsert": {"source": "import"}}, upsert=True
        )
        for uid, event in by_uid.items()
    ]
    imported = 0
    try:
        imported += (await db.events.bulk_write(writes, ordered=False)).upserted_count
    except BulkWriteError as error:
        if any(e["code"] != DUPLICATE_KEY for e in error.details["writeErrors"]):
            raise
        # The same import ran at the same moment and inserted some first. Now they are plain updates.
        imported += error.details["nUpserted"]
        imported += (await db.events.bulk_write(writes, ordered=False)).upserted_count
    return ImportOut(imported=imported, updated=len(by_uid) - imported)


@router.patch("/{event_id}")
async def patch_event(
    event_id: str, body: dict[str, Any], user: CurrentUser, db: DB, settings: Config
) -> EventOut:
    event = await editable_event(event_id, user, db, settings)
    changes = {field: body[field] for field in EventIn.model_fields if field in body}
    current = {
        "title": event["title"],
        "notes": event["notes"],
        "start": time_out(event["start"], event["all_day"]),
        "end": time_out(event["end"], event["all_day"]),
        "all_day": event["all_day"],
    }
    try:
        merged = EventIn(**(current | changes)).stored()
    except ValidationError as error:
        raise RequestValidationError([e | {"loc": ("body", *e["loc"])} for e in error.errors()]) from None

    # Save only what was sent, so edits of different fields in two tabs are both kept.
    changes = {field: merged[field] for field in changes}
    if not changes:
        return event_out(event, user["name"], user)
    unchanged = {"_id": event["_id"], "user_id": event["user_id"]}
    if changes.keys() & {"start", "end", "all_day"}:
        # The times must still be the ones just checked, so two edits cannot combine into end < start.
        unchanged |= {field: event[field] for field in ("start", "end", "all_day")}
    updated = await db.events.find_one_and_update(
        unchanged, {"$set": changes}, return_document=ReturnDocument.AFTER
    )
    if updated is None:
        raise HTTPException(409, "This event was changed at the same time, reload and try again")
    return event_out(updated, user["name"], user)


@router.delete("/{event_id}", status_code=204)
async def delete_event(event_id: str, user: CurrentUser, db: DB, settings: Config) -> None:
    event = await editable_event(event_id, user, db, settings)
    await db.events.delete_one({"_id": event["_id"]})


async def editable_event(event_id: str, user: dict, db: DB, settings: Settings) -> dict:
    event = await find_event(object_id(event_id), user, db)
    if event is None:
        raise HTTPException(404, "Event not found")
    if event["user_id"] != user["_id"]:
        owner = await db.users.find_one(MEMBER | {"_id": event["user_id"]}, {"squad": 1})
        if owner and can_see_squad(user, owner["squad"], settings):
            raise HTTPException(403, "You can only change your own events")
        raise HTTPException(404, "Event not found")
    if event["source"] not in EDITABLE:
        raise HTTPException(403, "Synced events can only be changed in the calendar they come from")
    return event


async def find_event(event_id: ObjectId, user: dict, db: DB) -> dict | None:
    """Finds manual and imported events of anyone, but synced ones only of `user`, and only as they are shown."""
    if event := await db.events.find_one({"_id": event_id}):
        return event
    hidden = await hidden_by_connection([user["_id"]], db)
    async for connection in db.calendar_connections.find({"user_id": user["_id"]}, {"provider": 1, "busy": 1}):
        for block in connection["busy"]:
            for piece in visible_pieces(block, hidden.get(connection["_id"], [])):
                if piece["_id"] == event_id:
                    return SYNCED | piece | {"user_id": user["_id"], "source": connection["provider"]}
    return None
