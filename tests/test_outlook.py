import logging
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import Person
from fakes import calendar_app
from fastapi.testclient import TestClient
from pymongo.errors import AutoReconnect

from blades.providers import Outlook
from blades.sync import Syncer

NOW = datetime.now(UTC).replace(microsecond=0)
DAY = NOW.replace(hour=0, minute=0, second=0)
NEXT = "https://graph.microsoft.com/v1.0/me/calendar/calendarView?$skiptoken=page2"


def graph_time(time, zone="UTC"):
    return {"dateTime": time.strftime("%Y-%m-%dT%H:%M:%S.0000000"), "timeZone": zone}


def event(start=1, end=2, show_as="busy", **fields):
    """Times are hours from now, or what Graph would send."""
    times = {
        name: graph_time(NOW + timedelta(hours=time)) if isinstance(time, int) else time
        for name, time in (("start", start), ("end", end))
    }
    return {"id": "x", "isAllDay": False, "isCancelled": False, "showAs": show_as} | times | fields


def all_day(start, end):
    return event(isAllDay=True, start=graph_time(start), end=graph_time(end))


def page(*events, next_link=None):
    body = {"value": list(events)}
    return 200, body | ({"@odata.nextLink": next_link} if next_link else {})


class FakeMicrosoft:
    """Rotates the refresh token on every use, as Microsoft does."""

    def __init__(self):
        self.forms, self.urls = [], []
        self.issued = 0
        self.token_error = None
        self.scope = "Calendars.ReadBasic"
        self.leave_out = ()
        self.pages = [page(event())]

    def __call__(self, request):
        if str(request.url) == "https://login.microsoftonline.com/common/oauth2/v2.0/token":
            self.forms.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            if self.token_error:
                return httpx.Response(400, json=self.token_error)
            self.issued += 1
            body = {"access_token": "access-1", "refresh_token": f"refresh-{self.issued}", "scope": self.scope}
            return httpx.Response(200, json={k: v for k, v in body.items() if k not in self.leave_out})
        assert request.method == "GET"
        assert request.url.host == "graph.microsoft.com"
        assert request.headers["authorization"] == "Bearer access-1"
        assert request.headers["prefer"] == 'outlook.timezone="UTC"'
        self.urls.append(str(request.url))
        reply = self.pages[(len(self.urls) - 1) % len(self.pages)]
        status, body, *headers = reply
        return httpx.Response(status, json=body, headers=headers[0] if headers else None)

    def reply(self, *pages):
        self.pages, self.urls = list(pages), []


@pytest.fixture
def microsoft():
    return FakeMicrosoft()


@pytest.fixture
def client(settings, google, microsoft, db):
    with TestClient(calendar_app(settings, google, outlook=microsoft)) as test_client:
        test_client.db = db
        yield test_client


@pytest.fixture
def alice(client):
    return Person(client, "alice", "M1")


def connect(person):
    url = person("POST", "/calendar/outlook/connect").json()["connect_url"]
    state = parse_qs(urlsplit(url).query)["state"][0]
    return person("POST", "/calendar/outlook/complete", json={"code": "the-code", "state": state})


def sync(person, db):
    db.calendar_connections.update_many({}, {"$set": {"last_synced_at": NOW - timedelta(minutes=5), "last_failed_at": None}})
    return person("POST", "/calendar/outlook/sync")


def listed(person):
    params = {"from": (DAY - timedelta(days=20)).isoformat(), "to": (DAY + timedelta(days=70)).isoformat()}
    return person("GET", "/events", params=params).json()


def hours(person):
    return [round((datetime.fromisoformat(e["start"]) - NOW) / timedelta(hours=1)) for e in listed(person)]


def test_connect_url(alice):
    url = alice("POST", "/calendar/outlook/connect").json()["connect_url"]
    assert url.startswith("https://login.microsoftonline.com/common/oauth2/v2.0/authorize?")
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert len(query.pop("state")) >= 40
    assert query == {
        "client_id": "client-id",
        "redirect_uri": "https://app.example/calendar/callback/outlook",
        "response_type": "code",
        "response_mode": "query",
        "scope": "offline_access https://graph.microsoft.com/Calendars.ReadBasic",
        "prompt": "select_account",
    }


def test_connect_and_sync(alice, microsoft):
    connection = connect(alice).json()
    assert (connection["provider"], connection["connected"], connection["last_error"]) == ("outlook", True, None)
    google, outlook = alice("GET", "/calendar/connections").json()
    assert (google["configured"], outlook) == (False, connection)
    [synced] = listed(alice)
    assert (synced["title"], synced["source"]) == ("Busy", "outlook")
    assert synced["editable"] is synced["all_day"] is False
    assert datetime.fromisoformat(synced["start"]) == NOW + timedelta(hours=1)

    assert microsoft.forms[0]["redirect_uri"] == "https://app.example/calendar/callback/outlook"
    query = {k: v[0] for k, v in parse_qs(urlsplit(microsoft.urls[0]).query).items()}
    assert query["$select"] == "start,end,isAllDay,isCancelled,showAs"  # never the subject
    window = [datetime.fromisoformat(query[k]) - NOW for k in ("startDateTime", "endDateTime")]
    assert [round(w / timedelta(days=1)) for w in window] == [-7, 60]


def test_what_counts_as_busy(alice, microsoft):
    shown = ["free", "workingElsewhere", "tentative", "busy", "oof", "unknown"]
    events = [event(n, n + 1, show_as) for n, show_as in enumerate(shown, 1)]
    cancelled, empty = event(8, 9, isCancelled=True), event(10, 10)
    microsoft.reply(page(*events, cancelled, empty))
    connect(alice)
    assert hours(alice) == [3, 4, 5, 6]


@pytest.mark.parametrize("offset", [0, 8, -2, 11, -11])
def test_all_day_events_keep_their_dates(alice, microsoft, offset):
    """Also when the midnights arrive converted to UTC from a zone `offset` hours behind it."""
    shift = timedelta(hours=offset)
    microsoft.reply(page(all_day(DAY + timedelta(days=3) + shift, DAY + timedelta(days=5) + shift)))
    connect(alice)
    [synced] = listed(alice)
    assert synced["all_day"] is True
    assert (synced["start"], synced["end"]) == tuple(str((DAY + timedelta(days=d)).date()) for d in (3, 5))


def test_paging(alice, microsoft):
    microsoft.reply(page(event(1, 2), next_link=NEXT), page(next_link=NEXT + "b"), page(event(3, 4)))
    connect(alice)
    assert hours(alice) == [1, 3]
    assert microsoft.urls[1:] == [NEXT, NEXT + "b"]


FAILURES = {
    "other host": [page(event(5, 6), next_link="https://evil.example/v1.0/me")],
    "lookalike host": [page(next_link="https://graph.microsoft.com.evil.example/")],
    "user info": [page(next_link="https://graph.microsoft.com@evil.example/")],
    "other port": [page(next_link="https://graph.microsoft.com:8443/")],
    "http": [page(next_link="http://graph.microsoft.com/v1.0/me")],
    "odd link": [page(next_link=5)],
    "endless pages": [page(event(5, 6), next_link=NEXT)],
    "second page fails": [page(event(5, 6), next_link=NEXT), (500, {})],
    "graph error": [(403, {"error": {"code": "ErrorAccessDenied", "message": "SECRET"}})],
    "no value": [(200, {})],
    "null value": [(200, {"value": None})],
    "no start": [(200, {"value": [{"showAs": "busy"}]})],
    "other time zone": [page(event(start=graph_time(NOW, "Pacific Standard Time")))],
    "bad time": [page(event(start={"dateTime": "soon", "timeZone": "UTC"}))],
}


@pytest.mark.parametrize("failure", FAILURES)
def test_failures_keep_events(alice, microsoft, db, failure):
    connect(alice)
    microsoft.reply(*FAILURES[failure])
    response = sync(alice, db)
    assert response.status_code == 502
    assert "SECRET" not in response.text
    assert hours(alice) == [1]
    microsoft.reply(page(event(3, 4)))
    assert sync(alice, db).status_code == 200
    assert hours(alice) == [3]


def test_rotated_refresh_tokens_are_stored_every_time(alice, microsoft, db, caplog):
    caplog.set_level(logging.DEBUG)
    connect(alice)
    sync(alice, db)
    microsoft.reply((500, {}))
    sync(alice, db)  # the new token is kept even if the fetch then fails
    sync(alice, db)
    assert [f["refresh_token"] for f in microsoft.forms[1:]] == ["refresh-1", "refresh-2", "refresh-3"]
    assert {f["scope"] for f in microsoft.forms} == {Outlook.SCOPE}
    stored = str(list(db.calendar_connections.find()))
    for secret in ("refresh-", "access-1", "client-secret", "the-code"):
        assert secret not in stored + caplog.text


def test_a_new_token_lost_before_saving_does_no_harm(alice, microsoft, db, monkeypatch):
    """Microsoft keeps the old token valid, so the next sync can still use it."""
    connect(alice)
    save = Syncer._save

    async def database_down(self, connection, changes):
        if "refresh_token" in changes:
            raise AutoReconnect
        return await save(self, connection, changes)

    monkeypatch.setattr(Syncer, "_save", database_down)
    assert sync(alice, db).status_code == 500
    assert hours(alice) == [1]
    monkeypatch.setattr(Syncer, "_save", save)
    microsoft.reply(page(event(3, 4)))
    assert sync(alice, db).json()["last_error"] is None
    assert hours(alice) == [3]
    sync(alice, db)
    assert [f["refresh_token"] for f in microsoft.forms[1:]] == ["refresh-1", "refresh-1", "refresh-3"]


APPROVAL = [
    {"error": "consent_required", "error_codes": [65001]},
    {"error": "invalid_grant", "error_codes": [90094], "error_description": "SECRET"},
    {"error": "access_denied", "error_codes": [90095]},
]


@pytest.mark.parametrize("error", APPROVAL)
def test_administrator_approval(alice, microsoft, db, error):
    microsoft.token_error = error
    response = connect(alice)
    assert response.status_code == 502
    assert "administrator" in response.json()["detail"] and "SECRET" not in response.text
    assert db.calendar_connections.count_documents({}) == 0

    microsoft.token_error = None
    connect(alice)
    microsoft.token_error = error  # approval withdrawn later
    connection = sync(alice, db).json()
    assert connection["needs_reconnect"] is True
    assert "administrator" in connection["last_error"]


@pytest.mark.parametrize("code", ["invalid_grant", "interaction_required"])
def test_revoked_access(alice, microsoft, db, code):
    connect(alice)
    microsoft.token_error = {"error": code, "error_codes": [50173]}
    response = sync(alice, db)
    assert (response.status_code, response.json()["needs_reconnect"]) == (200, True)
    assert hours(alice) == [1]


def test_expired_client_secret_is_not_the_users_fault(alice, microsoft, db):
    connect(alice)
    microsoft.token_error = {"error": "invalid_client", "error_codes": [7000222]}
    assert sync(alice, db).status_code == 502
    assert alice("GET", "/calendar/connections").json()[1]["needs_reconnect"] is False


def test_missing_permission_or_refresh_token(alice, microsoft):
    microsoft.scope = "User.Read"
    assert "permission" in connect(alice).json()["detail"]
    microsoft.scope, microsoft.leave_out = "https://graph.microsoft.com/Calendars.ReadBasic", ["refresh_token"]
    assert "lasting access" in connect(alice).json()["detail"]
    microsoft.leave_out = ["scope"]  # then everything asked for was granted
    assert connect(alice).status_code == 200


def test_both_calendars_at_once(settings, google, microsoft, db):
    def google_calendar(request):
        if "token" in str(request.url):
            scope = "https://www.googleapis.com/auth/calendar.freebusy"
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "scope": scope})
        return httpx.Response(200, json={"calendars": {"primary": {"busy": []}}})

    with TestClient(calendar_app(settings, google, google=google_calendar, outlook=microsoft)) as client:
        client.db = db
        alice = Person(client, "alice")
        connect(alice)
        state = parse_qs(urlsplit(alice("POST", "/calendar/google/connect").json()["connect_url"]).query)["state"][0]
        assert connect_with(alice, "outlook", state).status_code == 400
        assert connect_with(alice, "google", state).status_code == 200
        assert [c["connected"] for c in alice("GET", "/calendar/connections").json()] == [True, True]
        alice("DELETE", "/calendar/google")
        assert hours(alice) == [1]


def connect_with(person, provider, state):
    return person("POST", f"/calendar/{provider}/complete", json={"code": "c", "state": state})
