"""What differs between the kinds of outside connections. How they sync is in sync.py.

A connection is one document in the collection of its kind: the encrypted refresh token, the sync
status, and the copy of the synced data. A sync therefore swaps the copy in one atomic write: it
cannot half-finish, duplicate, or outlive a disconnect.
"""

import logging
from datetime import datetime, timedelta

from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from .db import random_id
from .hidden import affects
from .providers import Provider

log = logging.getLogger(__name__)

DAYS_BACK, DAYS_AHEAD = timedelta(days=7), timedelta(days=60)


class Calendars:
    providers = ("google", "outlook")
    collection = "calendar_connections"
    copy = "busy"  # the field with the synced data
    interval = timedelta(minutes=15)
    per_round = 0  # no limit
    # For messages: "This calendar is not connected", "The calendar took too long", "This calendar link has expired"
    this, the, link = "This calendar", "The calendar", "This calendar link"
    ended = "Access to this calendar has ended. Connect it again"

    def not_configured(self, provider: str) -> str:
        return f"{provider.title()} calendars are not set up yet"

    def new_connection(self) -> dict:
        return {"last_synced_at": None, "busy": []}

    def on_connect(self) -> dict:
        return {}

    async def fetch(
        self, db: AsyncDatabase, provider: Provider, access_token: str, connection: dict, now: datetime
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


KINDS = (Calendars(),)
KIND_OF = {provider: kind for kind in KINDS for provider in kind.providers}
CALENDARS = KIND_OF["google"]
