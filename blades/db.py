import secrets

from bson import ObjectId
from fastapi import HTTPException
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

# Records from before the login rewrite have no owner. They stay in the database but are never served.
OWNED_USER = {"firebase_uid": {"$type": "string"}}
MEMBER = OWNED_USER | {"member": True}


async def prepare_indexes(db: AsyncDatabase) -> None:
    # Names and emails may repeat. The first version of the API made both unique.
    for name, index in (await db.users.index_information()).items():
        if index.get("unique") and [field for field, _ in index["key"]] in (["email"], ["name"]):
            await db.users.drop_index(name)

    # Partial, because old records without a firebase_uid would otherwise all collide on null.
    await db.users.create_index("firebase_uid", unique=True, partialFilterExpression=OWNED_USER)
    await db.workouts.create_index([("user_id", 1), ("date", -1)])
    await db.workouts.create_index([("squad", 1), ("date", -1)])
    await unique_per_user(db.workouts, "client_id")
    # The first version used `busy_events`, which is left alone.
    await db.events.create_index([("user_id", 1), ("start", 1)])
    await unique_per_user(db.events, "client_id")
    await unique_per_user(db.events, "uid")
    await db.calendar_connections.create_index([("user_id", 1), ("provider", 1)], unique=True)
    await db.fitness_connections.create_index([("user_id", 1), ("provider", 1)], unique=True)
    await db.calendar_states.create_index("expires_at", expireAfterSeconds=0)
    await db.hidden_times.create_index(
        [("connection_id", 1), ("start", 1), ("end", 1), ("all_day", 1)], unique=True
    )
    await db.hidden_times.create_index("user_id")
    await db.hidden_times.create_index("expires_at", expireAfterSeconds=0)  # set by sync.py once it is too old


async def unique_per_user(collection: AsyncCollection, field: str) -> None:
    await collection.create_index(
        [("user_id", 1), (field, 1)], unique=True, partialFilterExpression={field: {"$type": "string"}}
    )


async def insert_once(collection: AsyncCollection, document: dict) -> tuple[dict, bool]:
    """Insert, unless this user already used the same client_id. Returns the stored document and whether it is new."""
    document = dict(document)
    key = {"user_id": document["user_id"], "client_id": document.pop("client_id")}
    if key["client_id"] is None:
        await collection.insert_one(document)  # adds _id
        return document, True
    try:
        await collection.insert_one(document := document | key)
        return document, True
    except DuplicateKeyError:
        existing = await collection.find_one(key)
    if existing is None:
        raise HTTPException(409, "This was deleted a moment ago, try again")
    return existing, False


async def delete_calendars(db: AsyncDatabase, owner: dict) -> None:
    """Delete the calendars of `owner` ({"user_id"}, maybe with {"provider"}) and everything hidden in them."""
    await db.calendar_connections.delete_many(owner)
    # Only what belongs to deleted connections, also from an earlier attempt that broke off here. A deleted
    # connection's id never comes back, so this cannot touch a calendar that is being connected again.
    used = await db.hidden_times.distinct("connection_id", owner)
    alive = await db.calendar_connections.distinct("_id", {"_id": {"$in": used}})
    await db.hidden_times.delete_many({"connection_id": {"$in": [i for i in used if i not in alive]}})


def random_id() -> ObjectId:
    """Unlike ordinary ids, this one reveals neither when it was made nor what was made before it."""
    return ObjectId(secrets.token_bytes(12))


def object_id(value: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(400, "Invalid id")
    return ObjectId(value)
