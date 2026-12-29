"""Copies busy times from connected calendars, on request and automatically.

Every sync first takes a lease on its connection document. That keeps two syncs, also of two
running copies of the API, from using the same refresh token at once: Microsoft hands out a new
one each time, and the last one must not get lost. The results are written only while the lease
and the connection are still the same, so a sync cannot bring back a disconnected calendar.
"""

import asyncio
import logging
import random
import secrets
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta

from bson import ObjectId
from cryptography.fernet import Fernet, InvalidToken
from pymongo import ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import PyMongoError

from .clock import Clock
from .config import Settings
from .db import MEMBER
from .hidden import affects
from .providers import AccessRevoked, Provider, ProviderError, Tokens

log = logging.getLogger(__name__)

DAYS_BACK, DAYS_AHEAD = timedelta(days=7), timedelta(days=60)
INTERVAL, MAX_BACKOFF = timedelta(minutes=15), timedelta(hours=6)
TICK = 60  # seconds between looking for connections that are due
CONCURRENCY = 4
# Seconds. Together less than MAX_WAIT in calendars.py, so whoever waits for a running sync sees how it ended.
REFRESH_TIMEOUT, FETCH_TIMEOUT = 10, 18
LEASE = timedelta(seconds=60)  # longer than a sync can take; only matters if the API dies during one


@dataclass
class Result:
    connection: dict | None  # as it is now; None if disconnected
    error: str | None = None


def random_id() -> ObjectId:
    """Ordinary ids count up, so a gap would tell others that a synced time was hidden."""
    return ObjectId(secrets.token_bytes(12))


def not_after(now: datetime) -> dict:
    """Matches a missing or null time too."""
    return {"$not": {"$gt": now}}


class Syncer:
    def __init__(
        self,
        db: AsyncDatabase,
        settings: Settings,
        providers: dict[str, Provider],
        clock: Clock,
        rng: Callable[[], float] = random.random,
    ):
        self._db = db
        self._settings = settings
        self._providers = providers
        self._clock = clock
        self._rng = rng

    async def run(self, connection: dict, tokens: Tokens | None = None, automatic: bool = False) -> Result | None:
        """Sync one connection. Returns None if another sync has the lease.

        `tokens` are the ones just received while connecting; otherwise the stored refresh token is used.
        An automatic sync runs only if it is due, and only its failures make the next ones wait longer.
        """
        now = self._clock.now()
        lease = ObjectId()
        query = {"_id": connection["_id"], "grant": connection["grant"], "lease_until": not_after(now)}
        if automatic:
            query |= {"next_sync_at": not_after(now), "needs_reconnect": False}
        # The document as it is now: its refresh token may be newer than the one in `connection`.
        connection = await self._db.calendar_connections.find_one_and_update(
            query,
            {"$set": {"lease": lease, "lease_until": now + LEASE}},
            projection={"busy": 0},
            return_document=ReturnDocument.AFTER,
        )
        if connection is None:
            return None
        try:
            return await self._run(connection, tokens, automatic)
        except Exception:
            with suppress(PyMongoError):
                await self._save(connection, self._failure(connection, "The last sync failed on our side", automatic))
            raise
        finally:
            with suppress(PyMongoError):
                await self._save(connection, {"lease": None, "lease_until": None})

    async def _run(self, connection: dict, tokens: Tokens | None, automatic: bool) -> Result:
        calendar = self._providers[connection["provider"]]
        try:
            try:
                if tokens is None:
                    async with asyncio.timeout(REFRESH_TIMEOUT):
                        tokens = await calendar.refresh(decrypt(self._settings, connection["refresh_token"]))
                    if tokens.refresh:  # replaces the old one; stored before anything else can fail
                        await self._save(connection, {"refresh_token": encrypt(self._settings, tokens.refresh)})
                now = self._clock.now()
                async with asyncio.timeout(FETCH_TIMEOUT):
                    blocks = await calendar.busy(tokens.access, now - DAYS_BACK, now + DAYS_AHEAD)
            except TimeoutError:
                raise ProviderError("The calendar took too long to answer") from None
        except ProviderError as error:
            changes = self._failure(connection, str(error), automatic, error.retry_after)
            if isinstance(error, AccessRevoked):
                changes["needs_reconnect"] = True
            return await self._finish(connection, changes, str(error))

        success = {
            "busy": [{"_id": random_id(), "start": s, "end": e, "all_day": all_day} for s, e, all_day in blocks],
            "last_synced_at": now,
            "last_error": None,
            "last_failed_at": None,
            "failures": 0,
            "blocked_until": None,
            "next_sync_at": now + INTERVAL * self._jitter(),
        }
        result = await self._finish(connection, success)
        if result.connection and result.connection.get("lease") == connection["lease"]:  # it was saved
            try:
                await self._expire_hidden_times(connection, success["busy"], now)
            except PyMongoError as error:  # the next sync does it
                log.warning("Could not expire hidden times: %s", type(error).__name__)
        return result

    async def _expire_hidden_times(self, connection: dict, busy: list[dict], now: datetime) -> None:
        """Let MongoDB delete the ones that have left the sync window and hide nothing any more.

        Doing it here and not by age alone matters: without syncs the old busy times stay stored, and
        an Outlook event that started long ago is synced whole. Neither may show up again.
        """
        # One more day, because all-day events have no time zone
        old = {"connection_id": connection["_id"], "end": {"$lte": now - DAYS_BACK - timedelta(days=1)}}
        useless = [h["_id"] async for h in self._db.hidden_times.find(old) if not any(affects(h, b) for b in busy)]
        if useless:
            await self._db.hidden_times.update_many({"_id": {"$in": useless}}, {"$set": {"expires_at": now}})

    def _failure(
        self, connection: dict, error: str, automatic: bool, retry_after: timedelta | None = None
    ) -> dict:
        now = self._clock.now()
        next_sync_at = connection.get("next_sync_at") or now
        changes = {"last_error": error, "last_failed_at": now, "blocked_until": now + retry_after if retry_after else None}
        if automatic:
            changes["failures"] = failures = connection.get("failures", 0) + 1
            next_sync_at = now + min(INTERVAL * 2 ** min(failures - 1, 10), MAX_BACKOFF) * self._jitter()
        return changes | {"next_sync_at": max(next_sync_at, now + (retry_after or timedelta(0)))}

    def _jitter(self) -> float:
        return 0.9 + 0.2 * self._rng()

    async def _save(self, connection: dict, changes: dict) -> dict | None:
        # Matches nothing if the user disconnected or reconnected, or if the lease ran out and was taken.
        return await self._db.calendar_connections.find_one_and_update(
            {field: connection[field] for field in ("_id", "grant", "lease")},
            {"$set": changes},
            projection={"busy": 0},
            return_document=ReturnDocument.AFTER,
        )

    async def _finish(self, connection: dict, changes: dict, error: str | None = None) -> Result:
        if saved := await self._save(connection, changes):
            return Result(saved, error)
        # This sync no longer counts, and neither does its error.
        key = {"user_id": connection["user_id"], "provider": connection["provider"]}
        return Result(await self._db.calendar_connections.find_one(key, {"busy": 0}))

    async def run_forever(self) -> None:
        await self._clock.sleep(10 * self._rng())
        while True:
            try:
                await self.sync_due()
            except Exception:
                log.exception("Automatic calendar sync failed")
            await self._clock.sleep(TICK * self._jitter())

    async def sync_due(self) -> None:
        """Sync every member's connection that is due, a few at a time."""
        members = [user["_id"] async for user in self._db.users.find(MEMBER, {"_id": 1})]
        due = {
            "user_id": {"$in": members},
            "provider": {"$in": list(self._providers)},
            "needs_reconnect": False,
            "next_sync_at": not_after(self._clock.now()),
        }
        found = self._db.calendar_connections.find(due, {"grant": 1}).sort("next_sync_at", 1)
        slots = asyncio.Semaphore(CONCURRENCY)

        async def one(connection: dict) -> None:
            async with slots:
                try:
                    await self.run(connection, automatic=True)
                except Exception:
                    log.exception("Automatic sync of connection %s failed", connection["_id"])

        async with asyncio.TaskGroup() as group:
            for connection in await found.to_list():
                group.create_task(one(connection))


def encrypt(settings: Settings, token: str) -> str:
    return Fernet(settings.token_encryption_key).encrypt(token.encode()).decode()


def decrypt(settings: Settings, token: str) -> str:
    try:
        return Fernet(settings.token_encryption_key).decrypt(token.encode()).decode()
    except InvalidToken:  # the key was changed
        raise AccessRevoked from None
