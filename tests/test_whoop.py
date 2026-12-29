"""WHOOP workouts, with a fake WHOOP that is as strict about tokens as the real one says it is."""

import asyncio
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from bson import ObjectId
from conftest import SOME_ID, Person
from fakes import FakeClock, calendar_app
from fastapi.testclient import TestClient

from blades import sync as sync_module
from blades.app import create_app
from blades.kinds import FITNESS
from blades.providers import Whoop
from blades.sports import sport_and_name
from blades.sync import Syncer

HEALTH_VALUE = 98712345678901234  # long, so that it cannot be a part of some random id
HEALTH = {"strain": HEALTH_VALUE, "average_heart_rate": HEALTH_VALUE, "zone_durations": {"zone_one": HEALTH_VALUE}}


class FakeWhoop:
    """One account per code. Every refresh ends the tokens from before it."""

    def __init__(self, clock):
        self.clock = clock
        self.accounts = {}  # name -> list of workouts
        self.valid = {}  # name -> number of the token pair that works
        self.forms, self.gets, self.revoked = [], [], []
        self.broken = lambda request: None  # may return another response
        self.scope = "read:workout offline"
        self.leave_out = []
        self.before = None  # an async function that runs before each answer
        self.after = None  # and one that runs when the answer is on its way
        self.requests = []

    def add(self, name, days_ago=0.0, minutes=60, **fields):
        start = self.clock.now() - timedelta(days=days_ago, hours=2)
        workout = {
            "id": str(uuid.uuid4()),
            "v1_id": HEALTH_VALUE,
            "user_id": HEALTH_VALUE,
            "start": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "end": (start + timedelta(minutes=minutes)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "timezone_offset": "Z",
            "sport_name": "rowing",
            "sport_id": HEALTH_VALUE,
            "score_state": "SCORED",
            "score": HEALTH | {"distance_meter": 1772.77035916},
        } | fields
        self.accounts.setdefault(name, []).append(workout)
        return workout

    async def __call__(self, request):
        self.requests.append((request.method, str(request.url.copy_with(query=None))))
        if self.before:
            await self.before(request)
        response = self.answer(request)
        if self.after:
            await self.after(request)
        return response

    def answer(self, request):
        if response := self.broken(request):
            return response
        url = str(request.url.copy_with(query=None))
        if url == Whoop.TOKEN_URL:
            return self.token({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        name, number = request.headers["authorization"].removeprefix("Bearer access-").rsplit("-", 1)
        if self.valid.get(name) != int(number):
            return httpx.Response(401)
        if url == Whoop.REVOKE_URL:
            assert request.method == "DELETE"
            self.revoked.append(name)
            del self.valid[name]
            return httpx.Response(204)
        assert (url, request.method) == (Whoop.WORKOUTS_URL, "GET")
        return self.page(name, dict(request.url.params))

    def token(self, form):
        assert (form["client_id"], form["client_secret"]) == ("client-id", "client-secret")
        self.forms.append(form)
        if form["grant_type"] == "authorization_code":
            name = form["code"]
        else:
            assert form["scope"] == "offline"
            name, number = form["refresh_token"].removeprefix("refresh-").rsplit("-", 1)
            if self.valid.get(name) != int(number):
                return httpx.Response(400, json={"error": "invalid_request", "error_description": "BODY-SECRET"})
        number = self.valid[name] = self.valid.get(name, 0) + 1
        body = {"access_token": f"access-{name}-{number}", "refresh_token": f"refresh-{name}-{number}"}
        body |= {"expires_in": 3600, "scope": self.scope, "token_type": "bearer"}
        return httpx.Response(200, json={k: v for k, v in body.items() if k not in self.leave_out})

    def page(self, name, query):
        self.gets.append((name, query))
        start, end = (datetime.fromisoformat(query[k]) for k in ("start", "end"))
        found = [
            w
            for w in self.accounts.get(name, [])
            if datetime.fromisoformat(w["end"]) >= start and datetime.fromisoformat(w["start"]) < end
        ]
        found.sort(key=lambda w: w["start"], reverse=True)
        first, limit = int(query.get("nextToken", "at-0").removeprefix("at-")), int(query["limit"])
        assert limit <= 25
        more = {"next_token": f"at-{first + limit}"} if first + limit < len(found) else {}
        return httpx.Response(200, json={"records": found[first : first + limit]} | more)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def whoop(clock):
    return FakeWhoop(clock)


@pytest.fixture
def client(settings, google, whoop, clock, db):
    with TestClient(calendar_app(settings, google, clock, whoop=whoop)) as test_client:
        test_client.db = db
        yield test_client


def start(person):
    url = person("POST", "/fitness/whoop/connect").json()["connect_url"]
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}["state"]


def complete(person, state, code):
    return person("POST", "/fitness/whoop/complete", json={"code": code, "state": state})


@pytest.fixture
def connected(client):
    def connect(uid, squad=None, shared=False, **claims):
        person = Person(client, uid, squad, **claims)
        response = complete(person, start(person), uid)
        assert (response.status_code, response.json()["last_error"]) == (200, None), response.text
        if shared:
            assert share(person).json()["shared"] is True
        return person

    return connect


@pytest.fixture
def coach(client):
    return Person(client, "coach")


def share(person, shared=True):
    return person("PATCH", "/fitness/whoop", json={"shared": shared})


def status(person):
    [connection] = person("GET", "/fitness/connections").json()
    return connection


def ids(person, query=""):
    return [w["id"] for w in person.workouts(query)]


def hidden(person):
    return person("GET", "/fitness/hidden-workouts").json()


def sync(person, clock, **later):
    clock.advance(**(later or {"minutes": 5}))
    return person("POST", "/fitness/whoop/sync")


# Connecting


def test_connect_url(client):
    alice = Person(client, "alice")
    url = alice("POST", "/fitness/whoop/connect").json()["connect_url"]
    assert url.startswith("https://api.prod.whoop.com/oauth/oauth2/auth?")
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert len(query.pop("state")) == 8
    assert query == {
        "client_id": "client-id",
        "redirect_uri": "https://app.example/fitness/callback/whoop",
        "response_type": "code",
        "scope": "read:workout offline",
    }
    states = {start(alice) for _ in range(50)}
    assert len(states) == 50 and {len(s) for s in states} == {8}


def test_connect_and_first_sync(client, whoop, clock):
    alice = Person(client, "alice", "M1")
    not_connected = {
        "provider": "whoop",
        "configured": True,
        "connected": False,
        "needs_reconnect": False,
        "last_synced_at": None,
        "last_error": None,
        "shared": False,
    }
    assert status(alice) == not_connected
    row = whoop.add("alice", days_ago=1, minutes=61.6)
    connection = complete(alice, start(alice), "alice").json()
    synced_at = clock.now().isoformat().replace("+00:00", "Z")
    assert connection == status(alice) == not_connected | {"connected": True, "last_synced_at": synced_at}
    [workout] = alice.workouts()
    assert workout | {"id": ""} == {
        "id": "",
        "user": {"id": alice.id, "name": "Alice"},
        "squad": "M1",
        "date": row["start"][:10],
        "sport": "Rowing",
        "type": None,
        "duration": 62,
        "intensity": None,
        "distance": 1773,
        "notes": None,
        "source": "whoop",
        "activity_name": "Rowing",
    }
    assert whoop.forms == [
        {
            "grant_type": "authorization_code",
            "code": "alice",
            "redirect_uri": "https://app.example/fitness/callback/whoop",
            "client_id": "client-id",
            "client_secret": "client-secret",
        }
    ]


def test_state_rules(client, whoop, clock, db):
    alice, bob = Person(client, "alice"), Person(client, "bob")
    state = start(alice)
    assert state not in str(list(db.calendar_states.find()))
    assert complete(bob, state, "bob").status_code == 400
    with ThreadPoolExecutor(5) as pool:
        codes = [r.status_code for r in pool.map(lambda _: complete(alice, state, "alice"), range(5))]
    assert sorted(codes) == [200, 400, 400, 400, 400]
    late = start(alice)
    clock.advance(minutes=11)
    assert "WHOOP" in complete(alice, late, "alice").json()["detail"]
    assert len(whoop.forms) == 1


def test_missing_permission_or_refresh_token(client, whoop, db):
    alice = Person(client, "alice")
    whoop.scope = "offline"
    assert "permission" in complete(alice, start(alice), "alice").json()["detail"]
    whoop.scope, whoop.leave_out = "read:workout offline", ["refresh_token"]
    response = complete(alice, start(alice), "alice")
    assert (response.status_code, "lasting access" in response.json()["detail"]) == (502, True)
    whoop.broken = lambda r: httpx.Response(400, json={"error": "invalid_grant"})
    assert complete(alice, start(alice), "alice").status_code == 400
    assert db.fitness_connections.count_documents({}) == 0


def test_not_configured(settings, google, db):
    with TestClient(calendar_app(settings, google)) as client:
        client.db = db
        alice = Person(client, "alice")
        assert (status(alice)["configured"], hidden(alice), alice.workouts()) == (False, [], [])
        for action in ("connect", "sync"):
            response = alice("POST", f"/fitness/whoop/{action}")
            assert (response.status_code, response.json()["detail"]) == (503, "WHOOP is not set up yet")
        assert complete(alice, "12345678", "x").status_code == 503
        assert share(alice).status_code == 404
        assert alice("DELETE", "/fitness/whoop").status_code == 204


def test_validation(connected):
    alice = connected("alice")
    for shared in (None, "true", 1):
        assert share(alice, shared).status_code == 422
    assert alice("POST", "/fitness/google/connect").status_code == 422
    assert alice("POST", "/calendar/whoop/connect").status_code == 422
    assert alice("PUT", "/fitness/hidden-workouts/nope").status_code == 400
    assert alice("DELETE", "/fitness/hidden-workouts/nope").status_code == 400
    assert status(alice)["shared"] is False


def test_only_what_is_needed_is_stored_logged_or_returned(connected, whoop, clock, db, caplog):
    caplog.set_level(logging.DEBUG)
    whoop.add("alice", minutes=61)
    alice = connected("alice")
    whoop_id = whoop.accounts["alice"][0]["id"]
    sync(alice, clock)
    whoop.broken = lambda r: httpx.Response(500, content=b"BODY-SECRET")
    replies = [sync(alice, clock), alice("GET", "/workouts"), alice("GET", "/fitness/connections")]
    [connection] = db.fitness_connections.find()
    [workout] = connection["workouts"]
    assert set(workout) == {"_id", "date", "sport", "activity_name", "duration", "distance"}
    stored = str([list(db[name].find()) for name in db.list_collection_names()])
    secrets = ["access-alice", "refresh-alice", "client-secret", "BODY-SECRET", whoop_id]
    for secret in (*secrets, str(HEALTH_VALUE)):
        assert secret not in stored
        assert secret not in "".join(r.text for r in replies)
        assert secret not in caplog.text


# What a workout looks like


@pytest.mark.parametrize(
    "start, offset, day",
    [
        ("2026-03-01T02:25:44.774Z", "-05:00", "2026-02-28"),
        ("2026-02-28T23:30:00.000Z", "+01:00", "2026-03-01"),
        ("2026-02-28T23:30:00.000Z", "+00:00", "2026-02-28"),
        ("2026-02-28T23:30:00.000Z", "Z", "2026-02-28"),
        ("2026-02-28T18:45:00.000Z", "+05:30", "2026-03-01"),
    ],
)
def test_date_is_the_local_one(start, offset, day):
    record = {"id": "x", "start": start, "end": start, "timezone_offset": offset, "score_state": "PENDING_SCORE"}
    activity = Whoop._activity(record)
    assert (activity.date, activity.minutes, activity.metres) == (day, 1, None)


@pytest.mark.parametrize(
    "fields, distance",
    [
        ({"score_state": "PENDING_SCORE", "score": None}, None),
        ({"score_state": "UNSCORABLE", "score": {}}, None),
        ({"score": HEALTH}, None),
        ({"score": {"distance_meter": 0}}, 0),
        ({"score": {"distance_meter": 5000}}, 5000),
        *(({"score": {"distance_meter": bad}}, None) for bad in (-1, 1e300, "5", True, [])),
    ],
)
def test_distance(connected, whoop, fields, distance):
    whoop.add("alice", **fields)
    [workout] = connected("alice").workouts()
    assert workout["distance"] == distance


@pytest.mark.parametrize(
    "name, expected",
    [
        ("rowing", ("Rowing", "Rowing")),
        ("Indoor-Rowing", ("Rowing", "Indoor Rowing")),
        ("weight_lifting", ("Weights", "Weight lifting")),
        ("  WEIGHTLIFTING ", ("Weights", "WEIGHTLIFTING")),
        ("mountain_biking", ("Cycling", "Mountain biking")),
        ("Spin", ("Cycling", "Spin")),
        ("trail  running", ("Running", "Trail running")),
        ("dog walking", ("Walking", "Dog walking")),
        ("hiit", ("OTHER", "HIIT")),
        ("water_polo", ("OTHER", "Water polo")),
        ("throwing", ("OTHER", "Throwing")),  # no match on a part of a word
        ("Track & Field", ("OTHER", "Track & Field")),
        ("___", ("OTHER", "Activity")),
        ("", ("OTHER", "Activity")),
        (None, ("OTHER", "Activity")),
        (7, ("OTHER", "Activity")),
        ("x" * 500, ("OTHER", "X" + "x" * 99)),
    ],
)
def test_sports(name, expected):
    assert sport_and_name(name) == expected


# Pages and failures


def test_pages(connected, whoop, clock):
    for day in range(60):
        whoop.add("alice", days_ago=day)
    alice = connected("alice")
    dates = [w["date"] for w in alice.workouts()]
    assert len(dates) == 60 and dates == sorted(dates, reverse=True)
    queries = [query for _, query in whoop.gets]
    assert [q.pop("nextToken", None) for q in queries] == [None, "at-25", "at-50"]
    assert queries[0] == queries[1] == queries[2]
    assert queries[0]["limit"] == "25"
    window = clock.now() - datetime.fromisoformat(queries[0]["start"])
    assert timedelta(days=90) <= window <= timedelta(days=92)


def test_a_workout_on_two_pages_counts_once(connected, whoop):
    row = whoop.add("alice")

    def twice(request):
        if request.method == "GET":
            more = {} if "nextToken" in request.url.params else {"next_token": "x"}
            return httpx.Response(200, json={"records": [row]} | more)

    whoop.broken = twice
    assert len(connected("alice").workouts()) == 1


def bad_page(**changes):
    return lambda whoop: httpx.Response(200, json={"records": [whoop.accounts["alice"][0] | changes]})


@pytest.mark.parametrize(
    "answer",
    [
        lambda _: httpx.Response(500),
        lambda _: httpx.Response(401),
        lambda _: httpx.Response(200, json=[]),
        lambda _: httpx.Response(200, json={}),
        lambda _: httpx.Response(200, json={"records": None}),
        lambda _: httpx.Response(200, json={"records": [None]}),
        lambda _: httpx.Response(200, json={"records": [], "next_token": 5}),
        lambda _: httpx.Response(200, json={"records": [], "next_token": "again"}),  # without end
        lambda _: httpx.Response(200, content=b"<html>"),
        bad_page(id=None),
        bad_page(start="yesterday"),
        bad_page(start="2026-01-01T10:00:00"),
        bad_page(timezone_offset="CET"),
        bad_page(timezone_offset=None),
    ],
)
def test_an_incomplete_answer_keeps_the_old_copy(connected, whoop, clock, answer):
    for day in range(30):
        whoop.add("alice", days_ago=day)
    alice = connected("alice")
    before = alice.workouts()
    synced_at = status(alice)["last_synced_at"]

    def second_page_fails(request):
        if "nextToken" in request.url.params:
            return answer(whoop)

    whoop.broken = second_page_fails
    response = sync(alice, clock, hours=23)
    assert response.status_code == 502
    assert (len(before), alice.workouts()) == (30, before)
    assert status(alice)["last_synced_at"] == synced_at and status(alice)["last_error"] == response.json()["detail"]
    whoop.broken = lambda _: None
    whoop.accounts["alice"].clear()
    assert sync(alice, clock).status_code == 200  # still a full one
    assert alice.workouts() == []


def test_rate_limit(connected, whoop, clock):
    alice = connected("alice")
    headers = {"X-RateLimit-Limit": "100, 100;window=60, 10000;window=86400", "X-RateLimit-Reset": "3600"}
    whoop.broken = lambda r: httpx.Response(429, headers=headers) if r.method == "GET" else None
    assert sync(alice, clock).status_code == 502
    whoop.broken = lambda _: None
    asked = len(whoop.forms)
    assert sync(alice, clock, minutes=50).status_code == 502
    assert len(whoop.forms) == asked
    assert sync(alice, clock, minutes=11).status_code == 200


# Tokens


def test_tokens_rotate_and_are_saved_first(connected, whoop, clock):
    alice = connected("alice")
    whoop.broken = lambda r: httpx.Response(500) if r.method == "GET" else None
    for _ in range(3):
        assert sync(alice, clock).status_code == 502
    whoop.broken = lambda _: None
    assert sync(alice, clock).json()["last_error"] is None
    assert [f["refresh_token"][-1] for f in whoop.forms[1:]] == ["1", "2", "3", "4"]


def test_simultaneous_syncs_refresh_once(connected, whoop, clock):
    alice = connected("alice")

    async def slowly(request):
        await asyncio.sleep(0.05)

    whoop.before = slowly
    clock.advance(minutes=5)
    with ThreadPoolExecutor(6) as pool:
        requests = [pool.submit(alice, "POST", "/fitness/whoop/sync") for _ in range(6)]
        while not all(r.done() for r in requests):
            time.sleep(0.005)
            clock.advance(milliseconds=100)
    replies = [r.result() for r in requests]
    assert {(r.status_code, r.json()["needs_reconnect"]) for r in replies} == {(200, False)}
    assert len(whoop.forms) == 2


def test_a_new_token_survives_the_end_of_the_app(connected, whoop, clock, client, db):
    """WHOOP has already ended the old token when its answer is on the way."""
    connected("alice")
    clock.advance(hours=2)
    waiting, syncer = asyncio.Event(), client.app.state.syncer

    async def slowly(request):
        waiting.set()
        await asyncio.sleep(0.05)

    whoop.before = slowly

    async def stopped_while_refreshing():
        task = asyncio.create_task(syncer.sync_due())
        await waiting.wait()
        task.cancel()
        await asyncio.wait([task])
        assert task.cancelled()

    client.portal.call(stopped_while_refreshing)
    assert whoop.gets == [whoop.gets[0]] and whoop.valid == {"alice": 2}
    whoop.before = None
    assert db.fitness_connections.find_one()["lease"] is None
    client.portal.call(syncer.sync_due)
    assert (whoop.valid, db.fitness_connections.find_one()["needs_reconnect"]) == ({"alice": 3}, False)


@pytest.mark.parametrize("error", ["invalid_grant", "invalid_request", "token_inactive"])
def test_access_ended_at_whoop(connected, whoop, clock, error):
    whoop.add("alice")
    alice = connected("alice")
    whoop.broken = lambda r: httpx.Response(400, json={"error": error})
    response = sync(alice, clock)
    assert (response.status_code, response.json()["needs_reconnect"]) == (200, True)
    assert response.json()["last_error"] == "Access to WHOOP has ended. Connect it again"
    assert len(alice.workouts()) == 1
    whoop.broken = lambda r: None
    assert complete(alice, start(alice), "alice").json()["needs_reconnect"] is False


def test_our_own_mistakes_do_not_ask_people_to_reconnect(connected, whoop, clock):
    alice = connected("alice")
    for answer in (httpx.Response(401, json={"error": "invalid_client"}), httpx.Response(400)):
        whoop.broken = lambda r, answer=answer: answer
        assert sync(alice, clock).status_code == 502
        assert status(alice)["needs_reconnect"] is False


# Schedule and copies


@pytest.fixture
def tick(client, whoop):
    def run():
        whoop.gets.clear()
        client.portal.call(client.app.state.syncer.sync_due)
        return [name for name, _ in whoop.gets]

    return run


def test_frugal_schedule(connected, whoop, clock, tick):
    for day in range(80):
        whoop.add("alice", days_ago=day)
    alice = connected("alice")
    clock.advance(minutes=50)
    assert tick() == []
    whoop.forms.clear()
    pages = []
    for _ in range(24):
        clock.advance(minutes=67)
        pages.append(len(tick()))
    assert sorted(pages) == [1] * 23 + [4]  # the last days each hour, everything once a day
    assert len(whoop.forms) == 24
    assert len(alice.workouts()) == 80


def test_recent_changes_show_soon_and_old_ones_within_a_day(connected, whoop, clock, tick):
    new, recent, old = (whoop.add("alice", days_ago=d) for d in (0, 3, 30))
    whoop.add("alice", days_ago=31)
    alice = connected("alice")
    first = ids(alice)
    whoop.accounts["alice"].remove(recent)
    whoop.accounts["alice"].remove(old)
    new["sport_name"] = "running"
    clock.advance(hours=2)
    latest = whoop.add("alice")
    tick()
    assert [w["sport"] for w in alice.workouts() if w["id"] == first[0]] == ["Running"]
    assert set(first) - set(ids(alice)) == {first[1]}
    assert len(ids(alice)) == 4 and latest
    clock.advance(hours=22)
    tick()
    assert len(ids(alice)) == 3 and first[2] not in ids(alice)


def test_workouts_leave_after_90_days(connected, whoop, clock, tick):
    whoop.add("alice", days_ago=88)
    whoop.add("alice", days_ago=95)
    alice = connected("alice")
    assert len(ids(alice)) == 1
    clock.advance(days=3)
    tick()
    assert ids(alice) == []


def test_a_start_edited_across_the_border_of_recent_ones(connected, whoop, clock, tick):
    """8 days ago is still fetched by a recent sync, though that replaces the last 7 days only."""
    row = whoop.add("alice", days_ago=3)
    whoop.add("alice", days_ago=20)
    alice = connected("alice")
    [workout, other] = ids(alice)
    for days_ago in (8, 2, 8.5, 6, 20, 1):
        start = clock.now() - timedelta(days=days_ago, hours=2)
        row["start"], row["end"] = start.isoformat(), (start + timedelta(hours=1)).isoformat()
        clock.advance(minutes=67)
        assert len(tick()) == 1
        shown = {w["id"]: w["date"] for w in alice.workouts()}
        assert len(alice.workouts()) == len(shown)
        if days_ago == 20:  # out of reach of a recent sync, so it looks deleted until the next full one
            assert set(shown) == {other}
        else:
            assert shown[workout] == start.date().isoformat() and len(shown) == 2


@pytest.mark.parametrize("zone", ["-12:00", "+14:00"])
def test_far_time_zones_neither_lose_nor_repeat_workouts(connected, whoop, clock, tick, zone):
    for hours in range(0, 24 * 12, 5):
        whoop.add("alice", days_ago=hours / 24, timezone_offset=zone, minutes=30)
    alice = connected("alice")
    before = alice.workouts()
    assert len(before) == 58
    clock.advance(minutes=67)
    assert len(tick()) < 3
    assert sorted(w["id"] for w in alice.workouts()) == sorted(w["id"] for w in before)


def test_copy_is_never_older_than_7_days(connected, whoop, clock, tick, db, coach):
    whoop.add("alice")
    alice = connected("alice", "M1", shared=True)
    [workout] = ids(alice)
    alice("PUT", f"/fitness/hidden-workouts/{workout}")
    whoop.add("alice")
    sync(alice, clock)
    assert (len(ids(alice)), len(hidden(alice)), len(ids(coach, "?scope=all"))) == (1, 1, 1)
    whoop.broken = lambda _: httpx.Response(500)
    clock.advance(days=6, hours=23)
    tick()
    assert (len(ids(alice)), len(hidden(alice))) == (1, 1)

    clock.advance(hours=1)  # and nothing runs
    assert (ids(alice), hidden(alice), ids(coach, "?scope=all")) == ([], [], [])
    assert len(db.fitness_connections.find_one()["workouts"]) == 2
    tick()
    assert db.fitness_connections.find_one()["workouts"] == []
    assert (status(alice)["connected"], status(alice)["shared"]) == (True, True)

    whoop.broken = lambda _: None
    clock.advance(hours=7)
    tick()  # brings it back, and what was hidden still is
    assert (len(ids(alice)), [w["id"] for w in hidden(alice)]) == (1, [workout])


def test_old_copies_are_deleted_at_startup_without_whoop_settings(connected, whoop, clock, settings, db):
    whoop.add("alice")
    connected("alice")
    db.fitness_connections.update_one({}, {"$set": {"last_synced_at": datetime.now(UTC) - timedelta(days=8)}})
    with TestClient(create_app(settings)):
        assert db.fitness_connections.find_one()["workouts"] == []


def test_many_due_connections_are_spread_over_rounds(client, whoop, tick, connected, clock, db):
    connected("alice")
    template = db.fitness_connections.find_one()
    users = db.users.insert_many([{"firebase_uid": f"u{n}", "member": True} for n in range(24)]).inserted_ids
    db.fitness_connections.insert_many([template | {"_id": ObjectId(), "user_id": user} for user in users])
    clock.advance(hours=2)
    whoop.broken = lambda r: httpx.Response(500)
    synced = []
    for _ in range(5):
        tick()
        synced.append(db.fitness_connections.count_documents({"failures": 1}))
    assert synced == [6, 12, 18, 24, 25]


def test_requests_per_minute_after_a_long_sleep(client, whoop, tick, connected, clock, db):
    """Two rounds can fall into one minute, and WHOOP allows 100 requests in it."""
    for n in range(270):
        whoop.add("p0", days_ago=n / 3)
    people = [f"p{n}" for n in range(12)]
    for name in people:
        whoop.accounts[name] = whoop.accounts["p0"]
        connected(name)

    def rounds():
        counts = []
        while db.fitness_connections.count_documents({"last_synced_at": {"$lt": clock.now()}}):
            whoop.requests.clear()
            tick()
            counts.append(len(whoop.requests))
        assert all(a + b <= 90 for a, b in zip(counts, counts[1:], strict=False)), counts
        return counts

    clock.advance(days=5)  # everyone needs a full sync
    assert len(rounds()) == 6
    clock.advance(hours=2)  # and here half of them
    half = [c["_id"] for c in db.fitness_connections.find().limit(6)]
    db.fitness_connections.update_many({"_id": {"$in": half}}, {"$set": {"full_synced_at": None}})
    assert len(rounds()) == 3


def test_calendars_and_whoop_sync_side_by_side(settings, google, whoop, clock, db):
    def google_calendar(request):
        if "token" in str(request.url):
            scope = "https://www.googleapis.com/auth/calendar.freebusy"
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "scope": scope})
        return httpx.Response(200, json={"calendars": {"primary": {"busy": []}}})

    whoop.add("alice")
    with TestClient(calendar_app(settings, google, clock, google=google_calendar, whoop=whoop)) as client:
        client.db = db
        alice = Person(client, "alice")
        url = alice("POST", "/calendar/google/connect").json()["connect_url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        assert complete(alice, state, "alice").status_code == 400
        assert alice("POST", "/calendar/google/complete", json={"code": "c", "state": state}).status_code == 200
        assert complete(alice, start(alice), "alice").status_code == 200
        clock.advance(hours=2)
        client.portal.call(client.app.state.syncer.sync_due)
        now = clock.now().isoformat().replace("+00:00", "Z")
        google_status = alice("GET", "/calendar/connections").json()[0]
        assert google_status["last_synced_at"] == status(alice)["last_synced_at"] == now
        assert "shared" not in google_status
        assert alice("DELETE", "/calendar/google").status_code == 204
        assert (status(alice)["connected"], len(ids(alice))) == (True, 1)
        assert alice("DELETE", "/fitness/whoop").status_code == 204
        assert ids(alice) == []


# Sharing


def views(alice, mate, coach):
    """How many workouts of Alice each of these lists shows."""
    lists = [
        (alice, "me"),
        (alice, "squad"),
        (mate, "squad"),
        (coach, "all"),
        (coach, "squad&squad=M1"),
        (coach, "squad&squad=M2"),
    ]
    return [sum(w["user"]["id"] == alice.id for w in who.workouts(f"?scope={scope}")) for who, scope in lists]


def test_sharing(connected, client, whoop, coach, db):
    whoop.add("alice")
    alice, mate = connected("alice", "M1"), Person(client, "mate", "M1")
    assert views(alice, mate, coach) == [1, 0, 0, 0, 0, 0]
    assert share(alice).json()["shared"] is True
    assert views(alice, mate, coach) == [1, 1, 1, 1, 1, 0]
    assert mate.workouts("?scope=squad")[0]["user"] == {"id": alice.id, "name": "Alice"}
    assert status(mate)["connected"] is False

    # Synced ones move along with their owner. Manual ones keep the squad they were made in.
    alice.add_workout()
    alice("PATCH", "/me", json={"squad": "M2"})
    assert views(alice, mate, coach) == [2, 1, 1, 2, 1, 1]
    assert {w["source"]: w["squad"] for w in alice.workouts()} == {"whoop": "M2", "manual": "M1"}
    alice("PATCH", "/me", json={"squad": None})
    assert views(alice, mate, coach) == [2, 2, 1, 2, 1, 0]  # without a squad, scope=squad means me

    complete(alice, start(alice), "alice")
    assert status(alice)["shared"] is True  # reconnecting keeps the choice
    share(alice, False)
    assert views(alice, mate, coach) == [2, 2, 1, 1, 1, 0]
    share(alice)
    alice("DELETE", "/fitness/whoop")
    complete(alice, start(alice), "alice")
    assert status(alice)["shared"] is False  # disconnecting forgets it


def test_nothing_reveals_unshared_or_hidden_workouts(connected, client, whoop, coach):
    for day in range(5):
        whoop.add("alice", days_ago=day)
    alice, mate = connected("alice", "M1"), Person(client, "mate", "M1")
    alice.add_workout(date="2020-01-01")
    shown, secret = ids(alice)[:2]

    def probes(workout):
        return [
            (r.status_code, r.text)
            for who in (mate, coach)
            for r in (
                who("DELETE", f"/workouts/{workout}"),
                who("PUT", f"/fitness/hidden-workouts/{workout}"),
                who("DELETE", f"/fitness/hidden-workouts/{workout}"),
            )
        ]

    nothing = probes(SOME_ID)
    assert {code for code, _ in nothing} == {404}
    assert probes(secret) == nothing
    assert len(coach.workouts("?scope=all&limit=1")) == 1  # unshared ones do not use up the limit
    assert len(coach.workouts("?scope=all")) == 1

    share(alice)
    alice("PUT", f"/fitness/hidden-workouts/{secret}")
    assert probes(secret) == probes(shown) == nothing
    everything = [who.workouts(q) for who, q in ((mate, "?scope=squad"), (coach, "?scope=all"))]
    assert secret not in json.dumps(everything) and [len(w) for w in everything] == [5, 5]
    assert len(coach.workouts("?scope=all&limit=2")) == 2
    assert hidden(mate) == hidden(coach) == []


def test_order_and_limit(connected, whoop, coach, clock):
    def day(ago):
        return (clock.now() - timedelta(days=ago, hours=2)).date().isoformat()

    for ago in (1, 3, 5):
        whoop.add("alice", days_ago=ago)
    alice = connected("alice", shared=True)
    for ago in (0, 2, 4, 3):
        alice.add_workout(date=day(ago))
    found = alice.workouts()
    assert [w["date"] for w in found] == [day(n) for n in (0, 1, 2, 3, 3, 4, 5)]
    assert [w["source"] for w in found if w["date"] != day(3)] == ["manual", "whoop", "manual", "manual", "whoop"]
    for limit in range(1, 8):
        assert alice.workouts(f"?limit={limit}") == coach.workouts(f"?scope=all&limit={limit}") == found[:limit]


def test_workouts_from_before_whoop_are_manual(client, db):
    alice = Person(client, "alice")
    old = {"date": "2026-01-10", "sport": "Row", "type": "UT2", "duration": 60, "squad": None}
    db.workouts.insert_one(old | {"user_id": ObjectId(alice.id)})
    [workout] = alice.workouts()
    assert (workout["source"], workout["activity_name"], workout["type"]) == ("manual", None, "UT2")
    assert alice("DELETE", f"/workouts/{workout['id']}").status_code == 204


# Hiding


def test_hiding(connected, whoop, clock, client):
    row = whoop.add("alice", days_ago=2, sport_name="water_polo")
    whoop.add("alice")
    alice, mate = connected("alice", "M1", shared=True), Person(client, "mate", "M1")
    keep, hide = ids(alice)
    assert alice("DELETE", f"/workouts/{hide}").status_code == 403
    for _ in range(2):
        assert alice("PUT", f"/fitness/hidden-workouts/{hide}").status_code == 204
    expected = {"provider": "whoop", "date": row["start"][:10], "sport": "OTHER", "activity_name": "Water polo"}
    assert hidden(alice) == [expected | {"id": hide, "duration": 60}]
    for hours in (1, 23):  # a recent sync and a full one
        assert sync(alice, clock, hours=hours).status_code == 200
        assert ids(alice) == ids(mate, "?scope=squad") == [keep]
    assert alice("DELETE", f"/workouts/{hide}").status_code == 403
    complete(alice, start(alice), "alice")
    assert ids(alice) == [keep]
    for _ in range(2):
        assert alice("DELETE", f"/fitness/hidden-workouts/{hide}").status_code == 204
    assert (ids(alice), hidden(alice)) == ([keep, hide], [])
    assert alice("PUT", f"/fitness/hidden-workouts/{SOME_ID}").status_code == 404
    manual = alice.add_workout().json()["id"]
    assert alice("PUT", f"/fitness/hidden-workouts/{manual}").status_code == 404

    alice("PUT", f"/fitness/hidden-workouts/{hide}")
    whoop.accounts["alice"].remove(row)
    sync(alice, clock)
    assert hidden(alice) == []


def test_ids_differ_between_people_and_connections(connected, whoop):
    row = whoop.add("alice")
    whoop.accounts["bob"] = [row]
    alice, bob = connected("alice"), connected("bob")
    first = ids(alice)
    assert len(first) == 1 and first != ids(bob)
    alice("DELETE", "/fitness/whoop")
    complete(alice, start(alice), "alice")
    assert len(ids(alice)) == 1 and ids(alice) != first


# Disconnecting


def test_disconnect_deletes_and_revokes(connected, whoop, clock, db):
    whoop.add("alice")
    alice, bob = connected("alice"), connected("bob")
    sync(alice, clock)
    assert alice("DELETE", "/fitness/whoop").status_code == 204
    assert whoop.revoked == ["alice"]
    assert (status(alice)["connected"], ids(alice)) == (False, [])
    assert [str(c["user_id"]) for c in db.fitness_connections.find()] == [bob.id]
    assert alice("DELETE", "/fitness/whoop").status_code == 204
    assert sync(alice, clock).status_code == 404
    assert whoop.revoked == ["alice"]


@pytest.mark.parametrize("url", [Whoop.TOKEN_URL, Whoop.REVOKE_URL])
@pytest.mark.parametrize("failure", ["status", "exception", "hangs"])
def test_disconnect_works_when_whoop_does_not(connected, whoop, monkeypatch, db, url, failure):
    alice = connected("alice")
    monkeypatch.setattr(sync_module, "REVOKE_TIMEOUT", 0.05)

    async def fail(request):
        if str(request.url) == url:
            if failure == "exception":
                raise RuntimeError
            if failure == "hangs":
                await asyncio.sleep(5)

    whoop.before = fail
    whoop.broken = lambda r: httpx.Response(500) if str(r.url) == url else None
    began = time.monotonic()
    assert alice("DELETE", "/fitness/whoop").status_code == 204
    assert time.monotonic() - began < 2
    assert (db.fitness_connections.count_documents({}), whoop.revoked) == (0, [])


def test_removed_member(connected, client, whoop, coach, db):
    whoop.add("alice")
    alice, mate = connected("alice", "M1", shared=True), Person(client, "mate", "M1")
    assert coach("DELETE", f"/users/{alice.id}/membership").status_code == 204
    assert whoop.revoked == ["alice"]
    assert db.fitness_connections.count_documents({}) == 0
    assert (mate.workouts("?scope=squad"), coach.workouts("?scope=all")) == ([], [])
    for method, path in (("GET", "connections"), ("GET", "hidden-workouts"), ("POST", "whoop/sync"), ("DELETE", "whoop")):
        assert alice(method, f"/fitness/{path}").status_code == 403


def test_removal_while_connecting(client, whoop, coach, db):
    alice = Person(client, "alice")
    removed = []

    async def remove(request):
        if not removed:
            removed.append(await client.app.state.db.users.update_one({"firebase_uid": "alice"}, {"$set": {"member": False}}))

    whoop.before = remove
    assert complete(alice, start(alice), "alice").status_code == 403
    assert (db.fitness_connections.count_documents({}), whoop.revoked) == (0, ["alice"])


def wait_until(condition):
    give_up = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < give_up, "waited too long"
        time.sleep(0.005)


class Pause:
    """Holds the first matching request until the test lets it go."""

    def __init__(self, method, url):
        self.wanted, self.reached, self.go_on = (method, url), False, False

    async def __call__(self, request):
        if not self.reached and (request.method, str(request.url.copy_with(query=None))) == self.wanted:
            self.reached = True
            while not self.go_on:
                await asyncio.sleep(0.002)


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("method, url", [("POST", Whoop.TOKEN_URL), ("GET", Whoop.WORKOUTS_URL)])
def test_disconnect_during_a_sync(connected, whoop, clock, db, where, method, url):
    """The sync neither brings anything back nor leaves the access at WHOOP behind."""
    whoop.add("alice")
    alice = connected("alice")
    clock.advance(minutes=5)
    pause = Pause(method, url)
    setattr(whoop, where, pause)
    with ThreadPoolExecutor(2) as pool:
        syncing = pool.submit(alice, "POST", "/fitness/whoop/sync")
        wait_until(lambda: pause.reached)
        assert alice("DELETE", "/fitness/whoop").status_code == 204
        pause.go_on = True
        response = syncing.result()
    assert (response.status_code, response.json()["detail"]) == (404, "WHOOP was disconnected")
    assert (db.fitness_connections.count_documents({}), whoop.revoked, whoop.valid) == (0, ["alice"], {})


@pytest.mark.parametrize("where", ["before", "after"])
@pytest.mark.parametrize("removed", [False, True])
def test_reconnecting_while_the_old_access_is_revoked(connected, whoop, coach, db, where, removed):
    whoop.add("alice")
    alice = connected("alice")
    pause = Pause("POST", Whoop.TOKEN_URL)
    setattr(whoop, where, pause)
    with ThreadPoolExecutor(2) as pool:
        if removed:
            disconnecting = pool.submit(coach, "DELETE", f"/users/{alice.id}/membership")
        else:
            disconnecting = pool.submit(alice, "DELETE", "/fitness/whoop")
        wait_until(lambda: pause.reached)
        db.users.update_one({"firebase_uid": "alice"}, {"$set": {"member": True}})
        assert complete(alice, start(alice), "alice").json()["connected"] is True
        pause.go_on = True
        assert disconnecting.result().status_code == 204
    assert (status(alice)["connected"], len(ids(alice))) == (True, 1)
    assert ("DELETE", Whoop.REVOKE_URL) not in whoop.requests


def test_reconnecting_during_a_sync_keeps_the_new_access(connected, whoop, clock, client, db):
    connected("alice")
    clock.advance(minutes=5)
    new = {"grant": ObjectId(), "refresh_token": "newer"}
    done = []

    async def reconnect(request):
        if not done:
            done.append(await client.app.state.db.fitness_connections.update_one({}, {"$set": new}))

    whoop.before = reconnect
    client.portal.call(client.app.state.syncer.run, db.fitness_connections.find_one())
    stored = db.fitness_connections.find_one()
    assert (stored["refresh_token"], stored["grant"], whoop.revoked) == ("newer", new["grant"], [])


def test_limits_fit_whoops(settings, db, clock):
    """Requests per person and day: a token and a page each hour, and the full window once."""
    syncs = timedelta(days=1) / FITNESS.interval
    assert syncs * 2 + 11 <= 10_000 / 150
    late = Syncer(db, settings, {}, clock, rng=lambda: 1)._failure({}, "x", True, interval=FITNESS.interval)
    assert late["next_sync_at"] - clock.now() == timedelta(minutes=66)
