"""What differs between the kinds of outside connections. How they sync is in sync.py.

A connection is one document in the collection of its kind: the encrypted refresh token, the sync
status, and the copy of the synced data. A sync therefore swaps the copy in one atomic write: it
cannot half-finish, duplicate, or outlive a disconnect.
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta

from bson import ObjectId
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from .db import random_id
from .hidden import affects
from .providers import Activity, CalendarProvider, FitnessProvider
from .sports import sport_and_name

log = logging.getLogger(__name__)

DAYS_BACK, DAYS_AHEAD = timedelta(days=7), timedelta(days=60)


class Calendars:
    providers = ("google", "outlook")
    collection = "calendar_connections"
    copy = "busy"  # the field with the synced data
    interval = timedelta(minutes=15)
    # For messages: "This calendar is not connected", "The calendar took too long", "This calendar link has expired"
    this, the, link = "This calendar", "The calendar", "This calendar link"
    ended = "Access to this calendar has ended. Connect it again"

    def not_configured(self, provider: str) -> str:
        return f"{provider.title()} calendars are not set up yet"

    def new_connection(self) -> dict:
        return {"last_synced_at": None, "busy": []}

    def on_connect(self) -> dict:
        return {}

    def round(self, now: datetime) -> list[tuple[dict, int]]:
        """Which of the due connections to sync in one round, and at most how many of them. 0 is no limit."""
        return [({}, 0)]

    async def fetch(
        self, db: AsyncDatabase, provider: CalendarProvider, access_token: str, connection: dict, now: datetime
    ) -> dict:
        """Return the fields to save. Raises ProviderError rather than returning only a part."""
        blocks = await provider.busy(access_token, now - DAYS_BACK, now + DAYS_AHEAD)
        return {"busy": [{"_id": random_id(), "start": s, "end": e, "all_day": all_day} for s, e, all_day in blocks]}

    async def saved(self, db: AsyncDatabase, connection: dict, changes: dict, now: datetime) -> None:
        """Let MongoDB delete the hidden times that have left the sync window and hide nothing any more.

        Doing it here and not by age alone matters: without syncs the old busy times stay stored, and
        an Outlook event that started long ago is synced whole. Neither may show up again.
        """
        # One more day, because all-day events have no time zone
        old = {"connection_id": connection["_id"], "end": {"$lte": now - DAYS_BACK - timedelta(days=1)}}
        try:
            useless = [
                h["_id"] async for h in db.hidden_times.find(old) if not any(affects(h, b) for b in changes["busy"])
            ]
            if useless:
                await db.hidden_times.update_many({"_id": {"$in": useless}}, {"$set": {"expires_at": now}})
        except PyMongoError as error:  # the next sync does it
            log.warning("Could not expire hidden times: %s", type(error).__name__)


class Fitness:
    """Workouts. WHOOP's terms allow a temporary copy only, and nobody else sees it unless its owner shares it."""

    providers = ("whoop",)
    collection = "fitness_connections"
    copy = "workouts"
    # WHOOP allows 100 requests a minute and 10,000 a day for the whole club. A sync takes a token request and
    # one page of 25 workouts for the last days, so 48 requests a day per person, and the full window once a day
    # some 10 more. That leaves room for well over 100 people.
    interval = timedelta(hours=1)
    # Connections per round of automatic sync, which is about a minute. With 3 workouts a day, a full sync takes 13
    # requests and a recent one 3, so even two rounds within a minute stay below 100, with room for manual syncs.
    FULL_PER_ROUND, RECENT_PER_ROUND = 2, 6
    this, the, link = "WHOOP", "WHOOP", "This WHOOP link"
    ended = "Access to WHOOP has ended. Connect it again"

    WINDOW, RECENT = timedelta(days=90), timedelta(days=7)
    FULL_EVERY = timedelta(hours=22)  # with a sync each hour, a workout deleted in WHOOP is gone within a day
    KEEP = timedelta(days=7)  # without a successful sync

    def not_configured(self, provider: str) -> str:
        return "WHOOP is not set up yet"

    def new_connection(self) -> dict:
        # `hidden` has ids of workouts, and `salt` goes into those ids, which are the same after each sync.
        return {"last_synced_at": None, "workouts": [], "shared": False, "hidden": [], "salt": secrets.token_bytes(16)}

    def on_connect(self) -> dict:
        return {"full_synced_at": None}  # it may be another WHOOP account now

    def round(self, now: datetime) -> list[tuple[dict, int]]:
        recently_full = {"$gt": now - self.FULL_EVERY}
        return [
            ({"full_synced_at": {"$not": recently_full}}, self.FULL_PER_ROUND),
            ({"full_synced_at": recently_full}, self.RECENT_PER_ROUND),
        ]

    def fresh(self, now: datetime) -> dict:
        """Matches connections whose copy may still be used."""
        return {"last_synced_at": {"$gt": now - self.KEEP}}

    async def fetch(
        self, db: AsyncDatabase, provider: FitnessProvider, access_token: str, connection: dict, now: datetime
    ) -> dict:
        full_synced_at = connection["full_synced_at"]
        full = full_synced_at is None or now - full_synced_at >= self.FULL_EVERY
        oldest, first_day = ((now - days).date().isoformat() for days in (self.WINDOW, self.RECENT))
        # Two days more than needed, because the dates are local ones and WHOOP compares times
        start = now - (self.WINDOW if full else self.RECENT) - timedelta(days=2)
        fetched = [
            self._stored(activity, connection)
            for activity in await provider.workouts(access_token, start, now)
            if activity.date >= oldest
        ]
        if full:
            return {"workouts": fetched, "full_synced_at": now}
        # From first_day on, what was not fetched is gone. Before it, the fetch says nothing about the others.
        # Nobody else changes them meanwhile, because this sync has the lease.
        stored = await db.fitness_connections.find_one({"_id": connection["_id"]}, {"workouts": 1}) or {"workouts": []}
        ids = {w["_id"] for w in fetched}
        older = [w for w in stored["workouts"] if oldest <= w["date"] < first_day and w["_id"] not in ids]
        return {"workouts": fetched + older}

    @staticmethod
    def _stored(activity: Activity, connection: dict) -> dict:
        sport, name = sport_and_name(activity.name)
        return {
            "_id": ObjectId(hashlib.sha256(connection["salt"] + activity.key.encode()).digest()[:12]),
            "date": activity.date,
            "sport": sport,
            "activity_name": name,
            "duration": activity.minutes,
            "distance": activity.metres,
        }

    async def saved(self, db: AsyncDatabase, connection: dict, changes: dict, now: datetime) -> None:
        pass

    async def delete_old_copies(self, db: AsyncDatabase, now: datetime) -> None:
        """While the API sleeps nobody does this, but `fresh` keeps them from being served."""
        old = {"last_synced_at": {"$lte": now - self.KEEP}, "workouts": {"$ne": []}}
        await db.fitness_connections.update_many(old, {"$set": {"workouts": [], "full_synced_at": None}})


KINDS = (Calendars(), Fitness())
KIND_OF = {provider: kind for kind in KINDS for provider in kind.providers}
CALENDARS, FITNESS = KINDS
