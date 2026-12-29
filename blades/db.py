from bson import ObjectId
from fastapi import HTTPException
from pymongo.asynchronous.database import AsyncDatabase

# Records from before the login rewrite have no owner. They stay in the database but are never served.
OWNED_USER = {"firebase_uid": {"$type": "string"}}


async def prepare_indexes(db: AsyncDatabase) -> None:
    # Names and emails may repeat. The first version of the API made both unique.
    for name, index in (await db.users.index_information()).items():
        if index.get("unique") and [field for field, _ in index["key"]] in (["email"], ["name"]):
            await db.users.drop_index(name)

    # Partial, because old records without a firebase_uid would otherwise all collide on null.
    await db.users.create_index("firebase_uid", unique=True, partialFilterExpression=OWNED_USER)
    await db.workouts.create_index([("user_id", 1), ("date", -1)])
    await db.workouts.create_index([("squad", 1), ("date", -1)])


def object_id(value: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(400, "Invalid id")
    return ObjectId(value)
