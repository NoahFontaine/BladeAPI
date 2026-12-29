"""Automatic sync, with a clock that only the test moves."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bson import ObjectId
from conftest import Person
from fakes import FakeClock, calendar_app
from fastapi.testclient import TestClient

from blades import sync
from blades.app import create_app
from blades.connections import MAX_WAIT
from blades.providers import Google, parse_retry_after
from blades.sync import Syncer


class FakeGoogleCalendars:
    """One calendar per person: connecting with the code "bob" gives the tokens of Bob."""

    def __init__(self):
        self.fetched = []
        self.refreshed = []
        self.failing = {}  # person -> response, or an exception to raise
        self.revoked = set()
        self.running = self.most_running = 0
        self.gate = None

    async def __call__(self, request):
        if str(request.url) == Google.TOKEN_URL:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            person = form.get("code") or form["refresh_token"].split("-")[0]
            if person in self.revoked:
                return httpx.Response(400, json={"error": "invalid_grant"})
            if "refresh_token" in form:
                self.refreshed.append(form["refresh_token"])
            refresh = f"{person}-{len(self.refreshed)}"
            return httpx.Response(200, json={"access_token": person, "refresh_token": refresh, "scope": Google.SCOPE})

        person = request.headers["authorization"].removeprefix("Bearer ")
        self.fetched.append(person)
        self.running += 1
        self.most_running = max(self.running, self.most_running)
        try:
            await asyncio.sleep(0.01)
            while self.gate and not self.gate():
                await asyncio.sleep(0.002)
        finally:
            self.running -= 1
        failure = self.failing.get(person)
        if isinstance(failure, Exception):
            raise failure
        return failure or httpx.Response(200, json={"calendars": {"primary": {"busy": []}}})


@pytest.fixture
def calendars():
    return FakeGoogleCalendars()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def app(settings, google, calendars, clock):
    return calendar_app(settings, google, clock, google=calendars)


@pytest.fixture
def client(app, db):
    with TestClient(app) as test_client:
        test_client.db = db
        yield test_client


@pytest.fixture
def connected(client):
    def connect(uid):
        person = Person(client, uid)
        state = parse_qs(urlsplit(person("POST", "/calendar/google/connect").json()["connect_url"]).query)["state"][0]
        response = person("POST", "/calendar/google/complete", json={"code": uid, "state": state})
        assert response.json()["last_error"] is None, response.text
        return person

    return connect


@pytest.fixture
def tick(client, calendars):
    """Run one round of automatic sync and return whose calendars were fetched."""

    def run():
        calendars.fetched.clear()
        client.portal.call(client.app.state.syncer.sync_due)
        return sorted(calendars.fetched)

    return run


def wait_until(condition):
    give_up = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < give_up, "waited too long"
        time.sleep(0.005)


def status(person):
    return person("GET", "/calendar/connections").json()[0]


def test_syncs_about_every_15_minutes(connected, tick, clock):
    alice = connected("alice")
    first = status(alice)["last_synced_at"]
    clock.advance(minutes=13)
    assert tick() == []
    clock.advance(minutes=4)
    assert tick() == ["alice"]
    assert status(alice)["last_synced_at"] > first
    assert tick() == []
    clock.advance(minutes=17)
    assert tick() == ["alice"]


def test_jitter_spreads_syncs(db, settings, clock):
    now = clock.now()
    early, late = (Syncer(db, settings, {}, clock, rng=lambda r=r: r)._failure({}, "x", True)["next_sync_at"] for r in (0, 1))
    assert (early - now, late - now) == (timedelta(minutes=13.5), timedelta(minutes=16.5))


def test_one_failure_does_not_stop_the_others(connected, tick, clock, calendars):
    people = {uid: connected(uid) for uid in ("alice", "bob", "carol", "dave")}
    calendars.failing = {"alice": RuntimeError("bug"), "bob": httpx.Response(500)}
    clock.advance(minutes=17)
    assert tick() == ["alice", "bob", "carol", "dave"]
    errors = {uid: status(person)["last_error"] for uid, person in people.items()}
    assert errors["alice"] and "500" in errors["bob"]
    assert errors["carol"] is errors["dave"] is None


def test_backoff(connected, tick, clock, calendars, db):
    connected("alice")
    calendars.failing["alice"] = httpx.Response(500)
    waits = []
    for _ in range(8):
        clock.time = db.calendar_connections.find_one()["next_sync_at"].replace(tzinfo=UTC) - timedelta(seconds=1)
        assert tick() == []
        clock.advance(seconds=1)
        assert tick() == ["alice"]
        waits.append(db.calendar_connections.find_one()["next_sync_at"].replace(tzinfo=UTC) - clock.now())
    expected = [15, 30, 60, 120, 240, 360, 360, 360]
    for wait, minutes in zip(waits, expected, strict=True):
        assert 0.89 * minutes < wait / timedelta(minutes=1) < 1.11 * minutes

    calendars.failing.clear()
    clock.advance(hours=7)
    assert tick() == ["alice"]
    clock.advance(minutes=17)  # back to normal at once
    assert tick() == ["alice"]


def test_manual_failures_do_not_delay_automatic_sync(connected, tick, clock, calendars, db):
    alice = connected("alice")

    def schedule():
        connection = db.calendar_connections.find_one()
        return connection["next_sync_at"].replace(tzinfo=UTC), connection["failures"]

    before = schedule()
    calendars.failing["alice"] = httpx.Response(500)
    clock.advance(minutes=2)
    calendars.fetched.clear()
    for _ in range(5):
        assert alice("POST", "/calendar/google/sync").status_code == 502
        clock.advance(seconds=5)
        assert alice("POST", "/calendar/google/sync").status_code == 502  # too soon to really try again
        clock.advance(seconds=11)
    assert calendars.fetched == ["alice"] * 5
    assert schedule() == before

    # Automatic failures count, and a manual success ends that
    for failures in (1, 2):
        clock.time = schedule()[0]
        tick()
        assert schedule()[1] == failures
    calendars.failing.clear()
    clock.advance(minutes=1)
    assert alice("POST", "/calendar/google/sync").status_code == 200
    next_sync_at, failures = schedule()
    assert failures == 0
    assert next_sync_at - clock.now() < timedelta(minutes=17)


def test_a_sync_request_answers_within_a_minute():
    longest_sync = timedelta(seconds=sync.REFRESH_TIMEOUT + sync.FETCH_TIMEOUT)
    assert longest_sync < MAX_WAIT  # so waiting requests see the outcome
    assert longest_sync + MAX_WAIT < timedelta(seconds=60)
    assert longest_sync < sync.LEASE


def test_retry_after(connected, tick, clock, calendars):
    alice = connected("alice")
    clock.advance(minutes=17)
    calendars.failing["alice"] = httpx.Response(429, headers={"Retry-After": "7200"})
    assert tick() == ["alice"]
    calendars.failing.clear()
    calendars.fetched.clear()
    clock.advance(minutes=119)
    assert tick() == []
    refused = alice("POST", "/calendar/google/sync")  # asking by hand does not get around it
    assert (refused.status_code, "busy" in refused.json()["detail"], calendars.fetched) == (502, True, [])
    clock.advance(minutes=2)
    assert alice("POST", "/calendar/google/sync").status_code == 200


def test_retry_after_header():
    assert parse_retry_after("120") == timedelta(minutes=2)
    assert parse_retry_after("99999999999999999999") == timedelta(days=1)
    wait = parse_retry_after(format_datetime(datetime.now(UTC) + timedelta(minutes=10), usegmt=True))
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)
    past = format_datetime(datetime.now(UTC) - timedelta(minutes=1), usegmt=True)
    assert [parse_retry_after(v) for v in (None, "", "0", "-5", "soon", past)] == [None] * 6


def test_skips_connections_that_need_reconnecting(connected, tick, clock, calendars):
    alice = connected("alice")
    calendars.revoked.add("alice")
    clock.advance(minutes=17)
    tick()
    assert status(alice)["needs_reconnect"] is True
    calendars.revoked.clear()
    calendars.refreshed.clear()
    clock.advance(days=1)
    assert tick() == calendars.refreshed == []


def test_skips_non_members_and_unconfigured_providers(connected, tick, clock, db):
    connected("alice")
    connected("bob")
    db.users.update_one({"firebase_uid": "bob"}, {"$set": {"member": False}})
    alice_id = db.users.find_one({"firebase_uid": "alice"})["_id"]
    db.calendar_connections.insert_one(
        {"user_id": alice_id, "provider": "outlook", "grant": ObjectId(), "needs_reconnect": False}
    )
    clock.advance(minutes=17)
    assert tick() == ["alice"]


def test_only_a_few_at_a_time(connected, tick, clock, calendars):
    people = [f"p{n}" for n in range(10)]
    for uid in people:
        connected(uid)
    clock.advance(minutes=17)
    calendars.most_running = 0
    assert tick() == people
    assert calendars.most_running == sync.CONCURRENCY == 4


def test_two_instances_share_the_work(connected, client, clock, calendars, settings, google, db):
    people = [f"p{n}" for n in range(6)]
    for uid in people:
        connected(uid)
    clock.advance(minutes=17)
    calendars.fetched.clear()
    first = client.app.state.syncer
    second = Syncer(first._db, first._settings, first._providers, clock)

    async def both():
        await asyncio.gather(first.sync_due(), second.sync_due())

    client.portal.call(both)
    assert sorted(calendars.fetched) == people
    # Every refresh used the newest token: nobody's was used twice
    assert len(set(calendars.refreshed)) == len(calendars.refreshed) == 6
    assert db.calendar_connections.count_documents({"lease": None, "failures": 0}) == 6


def test_lease_of_a_dead_instance_runs_out(connected, tick, clock, db):
    connected("alice")
    clock.advance(minutes=17)
    lease = {"lease": ObjectId(), "lease_until": clock.now() + sync.LEASE}
    db.calendar_connections.update_one({}, {"$set": lease})
    assert tick() == []
    clock.advance(minutes=4)
    assert tick() == ["alice"]


def test_a_sync_that_lost_its_lease_writes_nothing(connected, client, clock, calendars, db):
    alice = connected("alice")
    clock.advance(minutes=17)

    def lease_taken():
        db.calendar_connections.update_one({}, {"$set": {"lease": ObjectId(), "refresh_token": "newer"}})
        return True

    calendars.gate = lease_taken
    before = status(alice)["last_synced_at"]
    client.portal.call(client.app.state.syncer.sync_due)
    assert status(alice)["last_synced_at"] == before
    stored = db.calendar_connections.find_one()
    assert (stored["refresh_token"], stored["lease"] is None) == ("newer", False)


def test_uses_the_newest_refresh_token(connected, client, clock, db):
    """Another sync may have replaced the token after this one read the connection."""
    connected("alice")
    old = db.calendar_connections.find_one()
    clock.advance(minutes=17)
    client.portal.call(client.app.state.syncer.sync_due)
    client.portal.call(client.app.state.syncer.run, old)
    assert client.app.state.providers["google"].transport.handler.refreshed == ["alice-0", "alice-1"]


def test_slow_provider_times_out(connected, client, clock, calendars, monkeypatch):
    alice = connected("alice")
    monkeypatch.setattr(sync, "FETCH_TIMEOUT", 0.05)
    calendars.gate = lambda: False
    clock.advance(minutes=17)
    client.portal.call(client.app.state.syncer.sync_due)
    assert "too long" in status(alice)["last_error"]


def test_manual_sync_gives_up_waiting(connected, clock, db):
    alice = connected("alice")
    clock.advance(minutes=5)
    lease = {"lease": ObjectId(), "lease_until": clock.now() + timedelta(hours=1)}
    db.calendar_connections.update_one({}, {"$set": lease})
    before = status(alice)
    real_now = clock.now
    clock.now = lambda: (clock.advance(seconds=5), real_now())[1]  # time passes whenever someone looks
    response = alice("POST", "/calendar/google/sync")
    assert (response.status_code, response.json()) == (200, before)


def auto_tasks(client):
    async def names():
        return [t for t in asyncio.all_tasks() if "run_forever" in repr(t.get_coro())]

    return client.portal.call(names)


def test_starts_and_stops_with_the_app(settings, google, calendars, clock, db, connected):
    connected("alice")
    db.calendar_connections.update_one({}, {"$set": {"next_sync_at": None}})
    calendars.fetched.clear()
    app = calendar_app(settings, google, clock, auto_sync=True, google=calendars)
    calendars.gate = lambda: False  # the first fetch hangs until the app stops
    with TestClient(app) as client:
        wait_until(lambda: clock.sleeping)
        [task] = auto_tasks(client)
        assert calendars.fetched == []
        clock.advance(seconds=11)
        wait_until(lambda: calendars.running)
    assert task.done()
    assert (calendars.running, clock.sleeping) == (0, 0)
    assert db.calendar_connections.find_one()["lease"] is None  # so the next start can go on at once


def test_keeps_going_after_an_error(settings, google, calendars, clock, monkeypatch):
    rounds = []

    async def broken(self):
        rounds.append(1)
        raise RuntimeError("database down")

    monkeypatch.setattr(Syncer, "sync_due", broken)
    with TestClient(calendar_app(settings, google, clock, auto_sync=True, google=calendars)):
        for n in range(1, 4):
            wait_until(lambda: clock.sleeping)
            clock.advance(seconds=70)
            wait_until(lambda n=n: len(rounds) >= n)


def test_does_not_run_unless_asked_and_configured(settings, client):
    assert auto_tasks(client) == []  # configured, but not asked
    with TestClient(create_app(settings, auto_sync=True)) as unconfigured:
        assert auto_tasks(unconfigured) == []
