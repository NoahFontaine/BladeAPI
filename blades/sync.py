"""Copies data from outside connections, such as calendars, on request and automatically.

Every sync first takes a lease on its connection document. That keeps two syncs, also of two
running copies of the API, from using the same refresh token at once: Microsoft hands out a new
one each time, and the last one must not get lost. The results are written only while the lease
and the connection are still the same, so a sync cannot bring back what was disconnected.
What is copied, and to where, is in kinds.py.
"""

import asyncio
import logging
import random
from collections.abc import Callable, Coroutine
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
from .kinds import FITNESS, KIND_OF, KINDS, Calendars
from .providers import AccessRevoked, Provider, ProviderError, Tokens

log = logging.getLogger(__name__)

MAX_BACKOFF = timedelta(hours=6)
TICK = 60  # seconds between looking for connections that are due
CONCURRENCY = 4
# Seconds. Together less than MAX_WAIT in connections.py, so whoever waits for a running sync sees how it ended.
REFRESH_TIMEOUT, FETCH_TIMEOUT = 10, 18
REVOKE_TIMEOUT = 10
LEASE = timedelta(seconds=60)  # longer than a sync can take; only matters if the API dies during one


@dataclass
class Result:
    connection: dict | None  # as it is now; None if disconnected
    error: str | None = None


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
        now, kind = self._clock.now(), KIND_OF[connection["provider"]]
        lease = ObjectId()
        query = {"_id": connection["_id"], "grant": connection["grant"], "lease_until": not_after(now)}
        if automatic:
            query |= {"next_sync_at": not_after(now), "needs_reconnect": False}
        # The document as it is now: its refresh token may be newer than the one in `connection`.
        connection = await self._db[kind.collection].find_one_and_update(
            query,
            {"$set": {"lease": lease, "lease_until": now + LEASE}},
            projection={kind.copy: 0},
            return_document=ReturnDocument.AFTER,
        )
        if connection is None:
            return None
        try:
            return await self._run(connection, tokens, automatic)
        except Exception:
            failure = self._failure(
                connection, "The last sync failed on our side", automatic, interval=kind.interval
            )
            with suppress(PyMongoError):
                await self._save(connection, failure)
            raise
        finally:
            with suppress(PyMongoError):
                await self._save(connection, {"lease": None, "lease_until": None})

    async def _run(self, connection: dict, tokens: Tokens | None, automatic: bool) -> Result:
        provider, kind = self._providers[connection["provider"]], KIND_OF[connection["provider"]]
        try:
            try:
                if tokens is None:
                    tokens = await finish_anyway(self._new_tokens(connection))
                now = self._clock.now()
                async with asyncio.timeout(FETCH_TIMEOUT):
                    copy = await kind.fetch(self._db, provider, tokens.access, connection, now)
            except TimeoutError:
                raise ProviderError(f"{kind.the} took too long to answer") from None
        except ProviderError as error:
            message = str(error) or kind.ended
            changes = self._failure(connection, message, automatic, error.retry_after, kind.interval)
            if isinstance(error, AccessRevoked):
                changes["needs_reconnect"] = True
            return await self._finish(connection, changes, message)

        success = copy | {
            "last_synced_at": now,
            "last_error": None,
            "last_failed_at": None,
            "failures": 0,
            "blocked_until": None,
            "next_sync_at": now + kind.interval * self._jitter(),
        }
        result = await self._finish(connection, success)
        if result.connection and result.connection.get("lease") == connection["lease"]:  # it was saved
            await kind.saved(self._db, connection, copy, now)
        return result

    async def _new_tokens(self, connection: dict) -> Tokens:
        provider = self._providers[connection["provider"]]
        async with asyncio.timeout(REFRESH_TIMEOUT):
            tokens = await provider.refresh(decrypt(self._settings, connection["refresh_token"]))
        if tokens.refresh:  # replaces the old one; stored before anything else can fail
            saved = await self._save(connection, {"refresh_token": encrypt(self._settings, tokens.refresh)})
            if not saved and KIND_OF[connection["provider"]] is FITNESS:
                # Probably disconnected a moment ago, with a refresh token that this sync had just used up.
                await self.revoke(connection, tokens)
                raise ProviderError("Disconnected")  # never shown, see _finish
        return tokens

    async def revoke(self, connection: dict, tokens: Tokens | None = None) -> None:
        """End the access at the provider too, as far as possible, for a connection that was deleted here.

        Not if the user has connected again meanwhile, because that would end the new access as well.
        """
        provider = self._providers.get(connection["provider"])
        if provider is None or connection["needs_reconnect"]:
            return
        try:
            async with asyncio.timeout(REVOKE_TIMEOUT):
                tokens = tokens or await provider.refresh(decrypt(self._settings, connection["refresh_token"]))
                again = {"user_id": connection["user_id"], "provider": connection["provider"]}
                if not await self._db.fitness_connections.count_documents(again):
                    await provider.revoke(tokens.access)
        except Exception as error:
            log.warning("Could not revoke access to %s: %s", connection["provider"], type(error).__name__)

    def _failure(
        self,
        connection: dict,
        error: str,
        automatic: bool,
        retry_after: timedelta | None = None,
        interval: timedelta = Calendars.interval,
    ) -> dict:
        now = self._clock.now()
        next_sync_at = connection.get("next_sync_at") or now
        changes = {"last_error": error, "last_failed_at": now, "blocked_until": now + retry_after if retry_after else None}
        if automatic:
            changes["failures"] = failures = connection.get("failures", 0) + 1
            next_sync_at = now + min(interval * 2 ** min(failures - 1, 10), MAX_BACKOFF) * self._jitter()
        return changes | {"next_sync_at": max(next_sync_at, now + (retry_after or timedelta(0)))}

    def _jitter(self) -> float:
        return 0.9 + 0.2 * self._rng()

    async def _save(self, connection: dict, changes: dict) -> dict | None:
        # Matches nothing if the user disconnected or reconnected, or if the lease ran out and was taken.
        kind = KIND_OF[connection["provider"]]
        return await self._db[kind.collection].find_one_and_update(
            {field: connection[field] for field in ("_id", "grant", "lease")},
            {"$set": changes},
            projection={kind.copy: 0},
            return_document=ReturnDocument.AFTER,
        )

    async def _finish(self, connection: dict, changes: dict, error: str | None = None) -> Result:
        if saved := await self._save(connection, changes):
            return Result(saved, error)
        # This sync no longer counts, and neither does its error.
        kind = KIND_OF[connection["provider"]]
        key = {"user_id": connection["user_id"], "provider": connection["provider"]}
        return Result(await self._db[kind.collection].find_one(key, {kind.copy: 0}))

    async def run_forever(self) -> None:
        await self._clock.sleep(10 * self._rng())
        while True:
            try:
                await self.sync_due()
            except Exception:
                log.exception("Automatic sync failed")
            await self._clock.sleep(TICK * self._jitter())

    async def sync_due(self) -> None:
        """Sync every member's connection that is due, a few at a time."""
        await FITNESS.delete_old_copies(self._db, self._clock.now())
        members = [user["_id"] async for user in self._db.users.find(MEMBER, {"_id": 1})]
        async with asyncio.TaskGroup() as group:
            for kind in KINDS:
                now = self._clock.now()
                due = {
                    "user_id": {"$in": members},
                    "provider": {"$in": [name for name in kind.providers if name in self._providers]},
                    "needs_reconnect": False,
                    "next_sync_at": not_after(now),
                }
                slots = asyncio.Semaphore(CONCURRENCY)
                for which, limit in kind.round(now):
                    found = self._db[kind.collection].find(due | which, {"grant": 1, "provider": 1})
                    for connection in await found.sort("next_sync_at", 1).limit(limit).to_list():
                        group.create_task(self._sync_one(connection, slots))

    async def _sync_one(self, connection: dict, slots: asyncio.Semaphore) -> None:
        async with slots:
            try:
                await self.run(connection, automatic=True)
            except Exception:
                log.exception("Automatic sync of connection %s failed", connection["_id"])


async def finish_anyway(coroutine: Coroutine):
    """Even if this sync is cancelled, as when the API stops: a new refresh token must not get lost on its way here."""
    task = asyncio.create_task(coroutine)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        if not task.cancelled():
            task.exception()  # or asyncio reports it as forgotten
        raise


def encrypt(settings: Settings, token: str) -> str:
    return Fernet(settings.token_encryption_key).encrypt(token.encode()).decode()


def decrypt(settings: Settings, token: str) -> str:
    try:
        return Fernet(settings.token_encryption_key).decrypt(token.encode()).decode()
    except InvalidToken:  # the key was changed
        raise AccessRevoked from None
