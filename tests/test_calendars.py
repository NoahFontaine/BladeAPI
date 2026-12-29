import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import pytest
from conftest import Person
from cryptography.fernet import Fernet
from fakes import calendar_app
from fastapi.testclient import TestClient

from blades import connections
from blades.providers import Google

NOW = datetime.now(UTC).replace(microsecond=0)
SECRETS = ("refresh-1", "refresh-2", "access-1", "client-secret", "the-code", "BODY-SECRET")


def iso(**delta):
    return (NOW + timedelta(**delta)).isoformat().replace("+00:00", "Z")


class FakeCalendar:
    """Stands in for Google's token and freeBusy endpoints. Tests change its attributes."""

    def __init__(self):
        self.requests = []
        self.token = (200, {"access_token": "access-1", "refresh_token": "refresh-1", "scope": Google.SCOPE})
        self.refreshed = (200, {"access_token": "access-1", "scope": Google.SCOPE})
        self.set_busy((iso(hours=1), iso(hours=2)))
        self.during_exchange = self.during_refresh = self.during_fetch = lambda: None

    def set_busy(self, *blocks):
        busy = [{"start": start, "end": end} for start, end in blocks]
        self.freebusy = (200, {"calendars": {"primary": {"busy": busy}}})

    def forms(self, grant_type):
        return [f for url, f in self.requests if url == Google.TOKEN_URL and f["grant_type"] == grant_type]

    async def __call__(self, request):
        url = str(request.url)
        if url == Google.TOKEN_URL:
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.requests.append((url, form))
            connecting = form["grant_type"] == "authorization_code"
            await anyio.to_thread.run_sync(self.during_exchange if connecting else self.during_refresh)
            status, body = self.token if connecting else self.refreshed
        else:
            assert url == Google.FREEBUSY_URL
            assert request.headers["authorization"] == "Bearer access-1"
            self.requests.append((url, json.loads(request.content)))
            await anyio.to_thread.run_sync(self.during_fetch)
            status, body = self.freebusy
        if isinstance(status, Exception):
            raise status
        return httpx.Response(status, content=body) if isinstance(body, bytes) else httpx.Response(status, json=body)


@pytest.fixture
def calendar():
    return FakeCalendar()


@pytest.fixture
def client(settings, google, calendar, db):
    app = calendar_app(settings, google, google=calendar)
    with TestClient(app) as test_client:
        test_client.db = db
        yield test_client


@pytest.fixture
def alice(client):
    return Person(client, "alice", "M1")


def start(person):
    response = person("POST", "/calendar/google/connect")
    assert response.status_code == 200
    return parse_qs(urlsplit(response.json()["connect_url"]).query)["state"][0]


def complete(person, state, provider="google"):
    return person("POST", f"/calendar/{provider}/complete", json={"code": "the-code", "state": state})


def connect(person):
    response = complete(person, start(person))
    assert response.status_code == 200, response.text
    return response.json()


def status(person):
    return person("GET", "/calendar/connections").json()[0]


def events(person, scope="me"):
    params = {"from": iso(days=-20), "to": iso(days=70), "scope": scope}
    return person("GET", "/events", params=params).json()


def times(person):
    return [(e["start"], e["end"]) for e in events(person)]


def sync(person, db):
    """Sync as if the last one was a while ago."""
    db.calendar_connections.update_many({}, {"$set": {"last_synced_at": NOW - timedelta(minutes=5), "last_failed_at": None}})
    return person("POST", "/calendar/google/sync")


def test_connect_url(alice):
    url = alice("POST", "/calendar/google/connect").json()["connect_url"]
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert len(query.pop("state")) >= 40
    assert query == {
        "client_id": "client-id",
        "redirect_uri": "https://app.example/calendar/callback/google",
        "response_type": "code",
        "scope": "https://www.googleapis.com/auth/calendar.freebusy",
        "access_type": "offline",
        "prompt": "consent",
    }


def test_connect_and_first_sync(alice, calendar, db):
    assert status(alice) == {
        "provider": "google",
        "configured": True,
        "connected": False,
        "needs_reconnect": False,
        "last_synced_at": None,
        "last_error": None,
    }
    connection = connect(alice)
    assert connection == status(alice)
    assert (connection["connected"], connection["needs_reconnect"], connection["last_error"]) == (True, False, None)
    assert connection["last_synced_at"].endswith("Z")

    [event] = events(alice)
    assert event | {"id": ""} == {
        "id": "",
        "user": {"id": alice.id, "name": "Alice"},
        "title": "Busy",
        "notes": None,
        "start": iso(hours=1),
        "end": iso(hours=2),
        "all_day": False,
        "source": "google",
        "editable": False,
    }
    [form] = calendar.forms("authorization_code")
    assert form["redirect_uri"] == "https://app.example/calendar/callback/google"
    query = calendar.requests[-1][1]
    window = [datetime.fromisoformat(query[k]) - NOW for k in ("timeMin", "timeMax")]
    assert [round(w / timedelta(days=1)) for w in window] == [-7, 60]


def test_secrets_are_encrypted_and_never_logged_or_returned(alice, calendar, db, caplog):
    caplog.set_level(logging.DEBUG)
    state = start(alice)
    replies = [complete(alice, state), complete(alice, state)]
    calendar.freebusy = (500, b"BODY-SECRET")
    replies.append(sync(alice, db))
    calendar.refreshed = (400, {"error": "BODY-SECRET", "error_description": "BODY-SECRET"})
    replies.append(sync(alice, db))
    calendar.refreshed = (httpx.ConnectError("BODY-SECRET"), None)
    replies.append(sync(alice, db))
    replies.append(alice("GET", "/calendar/connections"))
    assert [r.status_code for r in replies] == [200, 400, 502, 502, 502, 200]

    stored = str([list(db[name].find()) for name in db.list_collection_names()])
    returned = "".join(r.text for r in replies)
    # DEBUG logs of the MongoDB driver show stored documents, which must be harmless too
    for secret in (*SECRETS, state):
        assert secret not in stored
        assert secret not in returned
        assert secret not in caplog.text


def test_someone_else_cannot_complete_a_state(client, alice, db):
    bob = Person(client, "bob")
    state = start(alice)
    assert complete(bob, state).status_code == 400
    assert status(bob)["connected"] is False
    assert db.calendar_connections.count_documents({}) == 0
    assert complete(alice, state).status_code == 200  # Bob's attempt did not use it up


def test_state_is_single_use_and_expires(alice, calendar, db):
    state = start(alice)
    with ThreadPoolExecutor(10) as pool:
        codes = [r.status_code for r in pool.map(lambda _: complete(alice, state), range(10))]
    assert sorted(codes) == [200] + [400] * 9
    assert len(calendar.forms("authorization_code")) == 1

    expired = start(alice)
    left = db.calendar_states.find_one()["expires_at"].replace(tzinfo=UTC) - datetime.now(UTC)
    assert timedelta(minutes=9) < left <= timedelta(minutes=10)
    db.calendar_states.update_many({}, {"$set": {"expires_at": NOW - timedelta(seconds=1)}})
    assert complete(alice, expired).status_code == 400
    assert complete(alice, "made-up").status_code == 400


def test_state_is_bound_to_the_provider(client, alice):
    client.app.state.providers["outlook"] = client.app.state.providers["google"]
    state = start(alice)
    assert complete(alice, state, "outlook").status_code == 400
    assert complete(alice, state).status_code == 200


@pytest.mark.parametrize(
    "reply, message",
    [
        ({"access_token": "access-1", "scope": Google.SCOPE}, "lasting access"),
        ({"access_token": "access-1", "refresh_token": "refresh-1", "scope": "openid"}, "permission"),
        ({"refresh_token": "refresh-1", "scope": Google.SCOPE}, "unexpected"),
        ([], "error"),
    ],
)
def test_unusable_token_answers(alice, calendar, db, reply, message):
    calendar.token = (200, reply)
    response = complete(alice, start(alice))
    assert response.status_code == 502
    assert message in response.json()["detail"]
    assert db.calendar_connections.count_documents({}) == 0


def test_code_exchange_failures(alice, calendar):
    calendar.token = (400, {"error": "invalid_grant"})
    assert complete(alice, start(alice)).status_code == 400
    calendar.token = (401, {"error": "invalid_client"})
    assert complete(alice, start(alice)).status_code == 502


def test_failed_first_sync_still_connects(alice, calendar, db):
    calendar.freebusy = (503, {})
    connection = connect(alice)
    assert (connection["connected"], connection["last_synced_at"]) == (True, None)
    assert "503" in connection["last_error"]
    calendar.set_busy((iso(hours=1), iso(hours=2)))
    assert sync(alice, db).json()["last_error"] is None
    assert len(events(alice)) == 1


def test_sync_replaces_events(alice, calendar, db):
    connect(alice)
    calendar.set_busy((iso(days=1), iso(days=2)), (iso(days=3), iso(days=3)))  # the empty one is skipped
    response = sync(alice, db)
    assert response.status_code == 200
    assert times(alice) == [(iso(days=1), iso(days=2))]
    assert calendar.forms("refresh_token")[0]["refresh_token"] == "refresh-1"
    calendar.set_busy()
    sync(alice, db)
    assert events(alice) == []


def test_offsets_are_converted(alice, calendar):
    zone = datetime.fromisoformat("2026-01-01T00:00:00+05:30").tzinfo
    calendar.set_busy(tuple((NOW + timedelta(hours=h)).astimezone(zone).isoformat() for h in (1, 2)))
    connect(alice)
    assert times(alice) == [(iso(hours=1), iso(hours=2))]


def test_no_second_sync_within_a_minute(alice, calendar):
    first = connect(alice)
    count = len(calendar.requests)
    assert alice("POST", "/calendar/google/sync").json() == first
    assert len(calendar.requests) == count


FAILURES = {
    "500": (500, {}),
    "401": (401, {"error": {"code": 401}}),
    "timeout": (httpx.ReadTimeout("slow"), None),
    "not json": (200, b"<html>"),
    "calendar error": (200, {"calendars": {"primary": {"errors": [{"reason": "notFound"}], "busy": []}}}),
    "calendar missing": (200, {"calendars": {}}),
    "no calendars": (200, {}),
    "no busy": (200, {"calendars": {"primary": {}}}),
    "null": (200, {"calendars": None}),
    "bad block": (200, {"calendars": {"primary": {"busy": [{"start": "x", "end": "y"}]}}}),
    "half a block": (200, {"calendars": {"primary": {"busy": [{"start": iso()}]}}}),
}


@pytest.mark.parametrize("failure", FAILURES)
def test_failed_sync_keeps_events(alice, calendar, db, failure):
    connect(alice)
    before = events(alice)
    calendar.freebusy = FAILURES[failure]
    response = sync(alice, db)
    assert response.status_code == 502
    assert events(alice) == before
    after = status(alice)
    assert after["last_error"] == response.json()["detail"]
    assert (after["connected"], after["needs_reconnect"]) == (True, False)

    calendar.set_busy((iso(days=1), iso(days=2)))
    assert sync(alice, db).json()["last_error"] is None
    assert times(alice) == [(iso(days=1), iso(days=2))]


def test_crash_during_sync_keeps_events(alice, calendar, db):
    connect(alice)
    before = events(alice)

    def crash():
        raise RuntimeError("boom")

    calendar.during_fetch = crash
    assert sync(alice, db).status_code == 500
    assert events(alice) == before


def test_revoked_access_needs_reconnect(alice, calendar, db):
    connect(alice)
    before = events(alice)
    calendar.refreshed = (400, {"error": "invalid_grant"})
    response = sync(alice, db)
    assert response.status_code == 200
    assert (response.json()["connected"], response.json()["needs_reconnect"]) == (True, True)
    assert response.json()["last_error"]
    assert events(alice) == before
    count = len(calendar.requests)
    assert sync(alice, db).json()["needs_reconnect"] is True
    assert len(calendar.requests) == count  # no point in asking again

    connection = connect(alice)
    assert (connection["needs_reconnect"], connection["last_error"]) == (False, None)
    assert db.calendar_connections.count_documents({}) == 1


def test_changed_encryption_key_needs_reconnect(alice, db):
    connect(alice)
    other = Fernet(Fernet.generate_key()).encrypt(b"refresh-1").decode()
    db.calendar_connections.update_one({}, {"$set": {"refresh_token": other}})
    assert sync(alice, db).json()["needs_reconnect"] is True


def test_replaced_refresh_token_is_stored(alice, calendar, db):
    connect(alice)
    calendar.refreshed = (200, {"access_token": "access-1", "refresh_token": "refresh-2"})
    calendar.freebusy = (500, {})
    sync(alice, db)  # kept even though the rest of the sync failed
    sync(alice, db)
    assert [f["refresh_token"] for f in calendar.forms("refresh_token")] == ["refresh-1", "refresh-2"]


def test_simultaneous_syncs_run_once(alice, calendar, db):
    connect(alice)
    db.calendar_connections.update_many({}, {"$set": {"last_synced_at": None}})
    calendar.requests.clear()
    calendar.during_fetch = lambda: time.sleep(0.2)
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: alice("POST", "/calendar/google/sync"), range(4)))
    assert [r.status_code for r in replies] == [200] * 4
    assert len({r.text for r in replies}) == 1  # the others waited for the first one's result
    assert len(calendar.requests) == 2  # one refresh and one fetch
    assert len(events(alice)) == 1


def test_simultaneous_failing_syncs_call_the_provider_once(alice, calendar, db):
    connect(alice)
    db.calendar_connections.update_many({}, {"$set": {"last_synced_at": None}})
    calendar.requests.clear()
    calendar.freebusy = (500, {})
    calendar.during_fetch = lambda: time.sleep(0.2)
    with ThreadPoolExecutor(4) as pool:
        replies = list(pool.map(lambda _: alice("POST", "/calendar/google/sync"), range(4)))
    assert [r.status_code for r in replies] == [502] * 4
    assert len({r.text for r in replies}) == 1
    assert len(calendar.requests) == 2  # one refresh and one fetch


def test_slow_code_exchange(alice, calendar, monkeypatch):
    monkeypatch.setattr(connections, "EXCHANGE_TIMEOUT", 0.05)
    calendar.during_exchange = lambda: time.sleep(0.2)
    response = complete(alice, start(alice))
    assert (response.status_code, "too long" in response.json()["detail"]) == (502, True)
    assert status(alice)["connected"] is False


def test_disconnect(client, alice, db):
    bob = Person(client, "bob")
    connect(alice)
    connect(bob)
    alice("POST", "/events", json={"title": "Mine", "start": iso(hours=5), "end": iso(hours=6), "all_day": False})
    for _ in range(2):  # repeating it is fine
        assert alice("DELETE", "/calendar/google").status_code == 204
    assert status(alice)["connected"] is False
    assert [e["title"] for e in events(alice)] == ["Mine"]
    assert len(events(bob)) == 1
    assert db.calendar_connections.count_documents({}) == 1
    assert alice("POST", "/calendar/google/sync").status_code == 404


def test_disconnect_during_sync_brings_nothing_back(alice, calendar, db):
    connect(alice)
    calendar.during_fetch = lambda: alice("DELETE", "/calendar/google")
    assert sync(alice, db).status_code == 404
    assert events(alice) == []
    assert db.calendar_connections.count_documents({}) == 0

    # The same during the first sync
    assert complete(alice, start(alice)).json()["connected"] is False
    assert db.calendar_connections.count_documents({}) == 0


def test_old_sync_cannot_touch_a_new_connection(alice, calendar, db):
    connect(alice)

    def reconnect():
        calendar.during_fetch = lambda: None
        alice("DELETE", "/calendar/google")
        calendar.set_busy((iso(days=1), iso(days=2)))
        connect(alice)
        calendar.set_busy((iso(days=8), iso(days=9)))  # what the old sync gets

    calendar.during_fetch = reconnect
    assert sync(alice, db).status_code == 200
    assert times(alice) == [(iso(days=1), iso(days=2))]


def test_synced_events_are_read_only_and_follow_the_squad(client, alice):
    mate, stranger = Person(client, "mate", "M1"), Person(client, "stranger", "W1")
    connect(alice)
    [event] = events(mate, "squad")
    assert (event["title"], event["source"], event["editable"]) == ("Busy", "google", False)
    assert events(stranger, "squad") == events(mate) == []
    [own] = events(alice)
    for viewer, event_id, code in ((alice, own["id"], 403), (mate, own["id"], 404), (mate, event["id"], 404)):
        assert viewer("PATCH", f"/events/{event_id}", json={"title": "x"}).status_code == code
        assert viewer("DELETE", f"/events/{event_id}").status_code == code
    alice("PATCH", "/me", json={"squad": "W1"})
    assert events(mate, "squad") == []
    assert len(events(stranger, "squad")) == 1


def test_outlook_is_not_configured_yet(alice):
    outlook = alice("GET", "/calendar/connections").json()[1]
    assert (outlook["provider"], outlook["configured"], outlook["connected"]) == ("outlook", False, False)
    assert alice("POST", "/calendar/outlook/connect").status_code == 503
    assert complete(alice, "x", "outlook").status_code == 503
    assert alice("POST", "/calendar/outlook/sync").status_code == 503
    assert alice("DELETE", "/calendar/outlook").status_code == 204
    assert alice("POST", "/calendar/yahoo/connect").status_code == 422


def test_revoked_sync_during_a_reconnect_returns_the_new_connection(alice, calendar, db):
    connect(alice)
    calendar.refreshed = (400, {"error": "invalid_grant"})
    calendar.during_refresh = lambda: connect(alice)
    response = sync(alice, db)
    assert response.status_code == 200
    assert response.json() == status(alice)
    assert (response.json()["needs_reconnect"], response.json()["last_error"]) == (False, None)


def test_synced_events_in_a_narrow_range(alice, calendar):
    calendar.set_busy(*((iso(hours=h), iso(hours=h + 1)) for h in (1, 2, 3, 4)))
    connect(alice)

    def found(start, end):
        events = alice("GET", "/events", params={"from": iso(**start), "to": iso(**end)}).json()
        return [event["start"] for event in events]

    # The blocks that end at the start or start at the end of the range only touch it
    assert found({"hours": 2}, {"hours": 4}) == [iso(hours=2), iso(hours=3)]
    assert found({"minutes": 150}, {"minutes": 151}) == [iso(hours=2)]
    assert found({"minutes": 179}, {"minutes": 181}) == [iso(hours=2), iso(hours=3)]
    assert found({"hours": 5}, {"hours": 9}) == found({"hours": -3}, {"hours": 1}) == []


def remove(client, person):
    coach = Person(client, "coach")
    assert coach("DELETE", f"/users/{person.id}/membership").status_code == 204


def test_removing_a_member_deletes_their_connections(client, alice, db):
    bob = Person(client, "bob")
    connect(alice)
    connect(bob)
    remove(client, alice)
    assert [str(c["user_id"]) for c in db.calendar_connections.find()] == [bob.id]


def test_removal_during_a_sync(client, alice, calendar, db):
    connect(alice)
    calendar.during_fetch = lambda: remove(client, alice)
    assert sync(alice, db).status_code == 404
    assert db.calendar_connections.count_documents({}) == 0


@pytest.mark.parametrize("moment", ["during_exchange", "during_fetch"])
def test_removal_during_a_connect(client, alice, calendar, db, moment):
    setattr(calendar, moment, lambda: remove(client, alice))
    response = complete(alice, start(alice))
    assert response.status_code == 403 or response.json()["connected"] is False
    assert db.calendar_connections.count_documents({}) == 0
