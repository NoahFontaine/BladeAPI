from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import anyio
import httpx
import pytest
from bson import ObjectId
from conftest import SOME_ID, Person
from fakes import FakeClock, calendar_app
from fastapi.testclient import TestClient

from blades import events as event_routes
from blades import hidden
from blades.providers import Google

DAY = datetime(2026, 1, 10, tzinfo=UTC)
RANGE = {"from": "2026-01-01T00:00:00Z", "to": "2026-02-01T00:00:00Z"}


def at(hour):
    return (DAY + timedelta(hours=hour)).isoformat().replace("+00:00", "Z")


def date(day):
    return f"2026-01-{day:02}"


def timed(start, end):
    start, end = (DAY + timedelta(hours=h) for h in (start, end))
    return {"_id": ObjectId(), "start": start, "end": end, "all_day": False}


def whole_days(start, end):
    first = DAY.replace(day=1)
    days = [first + timedelta(days=d - 1) for d in (start, end)]
    return {"_id": ObjectId(), "start": days[0], "end": days[1], "all_day": True}


def give_calendar(person, *blocks, provider="google"):
    """As if this calendar was connected and synced."""
    connection = {"user_id": ObjectId(person.id), "provider": provider, "busy": list(blocks)}
    return person.client.db.calendar_connections.insert_one(connection).inserted_id


def hide(person, start, end, all_day=False, provider="google"):
    convert = date if all_day else at
    body = {"provider": provider, "start": convert(start), "end": convert(end), "all_day": all_day}
    return person("POST", "/hidden-times", json=body)


def hidden_times(person):
    response = person("GET", "/hidden-times")
    assert response.status_code == 200
    return response.json()


def events(person, scope="me", **params):
    response = person("GET", "/events", params=RANGE | {"scope": scope} | params)
    assert response.status_code == 200, response.text
    return response.json()


def hours(person, **params):
    """The visible timed events as (start, end) in hours of January 10th."""
    found = [e for e in events(person, **params) if not e["all_day"]]
    times = [(datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])) for e in found]
    return [tuple(int((t - DAY) / timedelta(hours=1)) for t in pair) for pair in times]


def days(person):
    return [(int(e["start"][-2:]), int(e["end"][-2:])) for e in events(person) if e["all_day"]]


@pytest.fixture
def alice(person):
    return person("alice", "M1")


def test_hide_list_and_show_again(alice):
    give_calendar(alice, timed(9, 10), timed(12, 13))
    before = events(alice)
    response = hide(alice, 9, 10)
    assert response.status_code == 201
    record = response.json()
    assert record == {"id": record["id"], "provider": "google", "start": at(9), "end": at(10), "all_day": False}
    assert hours(alice) == [(12, 13)]
    earlier = hide(alice, 8, 13).json()
    assert hidden_times(alice) == [earlier, record]
    for item in (earlier, record):
        assert alice("DELETE", f"/hidden-times/{item['id']}").status_code == 204
    assert events(alice) == before  # ids included
    assert hidden_times(alice) == []
    assert alice("DELETE", f"/hidden-times/{record['id']}").status_code == 404
    assert alice("DELETE", "/hidden-times/nope").status_code == 400


@pytest.mark.parametrize(
    "hides, left",
    [
        ([(9, 17)], []),
        ([(8, 18)], []),
        ([(9, 11)], [(11, 17)]),
        ([(7, 11)], [(11, 17)]),
        ([(15, 17)], [(9, 15)]),
        ([(15, 20)], [(9, 15)]),
        ([(12, 13)], [(9, 12), (13, 17)]),
        ([(14, 15), (10, 11)], [(9, 10), (11, 14), (15, 17)]),
        ([(10, 12), (11, 13)], [(9, 10), (13, 17)]),
        ([(10, 14), (11, 12)], [(9, 10), (14, 17)]),
        ([(10, 12), (12, 13)], [(9, 10), (13, 17)]),
        ([(9, 13), (13, 17)], []),
    ],
    ids=str,
)
def test_what_is_left_of_a_block(alice, hides, left):
    give_calendar(alice, timed(9, 17))
    for start, end in hides:
        assert hide(alice, start, end).status_code == 201
    assert hours(alice) == left


def test_blocks_that_only_touch_stay(alice):
    give_calendar(alice, timed(8, 9), timed(9, 10), timed(10, 11))
    hide(alice, 9, 10)
    assert hours(alice) == [(8, 9), (10, 11)]
    assert hide(alice, 11, 12).status_code == hide(alice, 7, 8).status_code == 404


def test_all_day_and_timed_do_not_affect_each_other(alice):
    give_calendar(alice, timed(9, 10), whole_days(10, 13))
    assert hide(alice, 0, 24).status_code == 201
    assert (hours(alice), days(alice)) == ([], [(10, 13)])
    alice("DELETE", f"/hidden-times/{hidden_times(alice)[0]['id']}")

    assert hide(alice, 11, 12, all_day=True).json()["start"] == date(11)
    assert days(alice) == [(10, 11), (12, 13)]
    assert hours(alice) == [(9, 10)]
    # Overlapping only the other kind is not enough
    assert hide(alice, 13, 14).status_code == 404
    assert hide(alice, 20, 21, all_day=True).status_code == 404


def test_other_providers_people_and_own_events_are_untouched(alice, person):
    bob = person("bob", "M1")
    give_calendar(alice, timed(9, 10))
    give_calendar(alice, timed(9, 10), provider="outlook")
    give_calendar(bob, timed(9, 10))
    own = {"title": "Mine", "start": at(9), "end": at(10), "all_day": False}
    alice("POST", "/events", json=own)
    alice("POST", "/events/import", json={"events": [own | {"uid": "1"}]})
    record = hide(alice, 9, 10).json()
    assert sorted(e["source"] for e in events(alice)) == ["import", "manual", "outlook"]
    assert len(events(bob)) == 1
    assert hidden_times(bob) == []
    assert bob("DELETE", f"/hidden-times/{record['id']}").status_code == 404
    assert len(hidden_times(alice)) == 1


def test_repeats_give_one_record(alice, db):
    give_calendar(alice, timed(9, 10))
    with ThreadPoolExecutor(20) as pool:
        responses = list(pool.map(lambda _: hide(alice, 9, 10), range(40)))
    assert sorted(r.status_code for r in responses) == [200] * 39 + [201]
    assert len({r.text for r in responses}) == 1
    assert db.hidden_times.count_documents({}) == 1
    # The same moment written with another offset
    same = {"provider": "google", "start": "2026-01-10T11:00:00+02:00", "end": at(10), "all_day": False}
    assert alice("POST", "/hidden-times", json=same).status_code == 200


def test_cap(alice, person, monkeypatch, db):
    assert hidden.MAX_PER_USER == 1000
    monkeypatch.setattr(hidden, "MAX_PER_USER", 5)
    bob = person("bob")
    give_calendar(alice, timed(0, 100))
    give_calendar(bob, timed(0, 100))
    with ThreadPoolExecutor(20) as pool:
        codes = [r.status_code for r in pool.map(lambda n: hide(alice, n, n + 1), range(30))]
    assert set(codes) <= {201, 409}
    assert db.hidden_times.count_documents({}) == codes.count(201) <= 5
    for n in range(40, 46):
        hide(alice, n, n + 1)
    assert len(hidden_times(alice)) == 5
    assert hide(alice, 60, 61).status_code == 409
    first = hidden_times(alice)[0]
    repeat = {k: first[k] for k in ("provider", "start", "end", "all_day")}
    assert alice("POST", "/hidden-times", json=repeat).status_code == 200
    assert hide(bob, 1, 2).status_code == 201
    alice("DELETE", f"/hidden-times/{first['id']}")
    assert hide(alice, 60, 61).status_code == 201


@pytest.mark.parametrize(
    "bad",
    [
        {"provider": "yahoo"},
        {"provider": None},
        {"end": at(9)},
        {"start": "2026-01-10T09:00:00"},
        {"start": 5},
        {"all_day": True},
        {"all_day": None},
    ],
    ids=str,
)
def test_validation(alice, db, bad):
    give_calendar(alice, timed(9, 10))
    body = {"provider": "google", "start": at(9), "end": at(10), "all_day": False} | bad
    assert alice("POST", "/hidden-times", json=body).status_code == 422
    assert db.hidden_times.count_documents({}) == 0


def test_without_a_calendar(alice):
    """No provider is configured in this app."""
    assert hidden_times(alice) == []
    assert hide(alice, 9, 10).status_code == 404
    assert alice("DELETE", f"/hidden-times/{SOME_ID}").status_code == 404


def test_the_owners_ids_are_unique_and_stable(alice):
    give_calendar(alice, timed(9, 17), timed(18, 22))
    for start in (10, 12, 14, 19):
        hide(alice, start, start + 1)
    first = events(alice)
    assert len(first) == len({e["id"] for e in first}) == 6
    assert events(alice) == first
    # Also when only part of the block is asked for
    late = events(alice, **{"from": at(16), "to": at(17)})
    assert [e["id"] for e in late] == [first[3]["id"]]


def test_pieces_outside_the_range_are_left_out(alice):
    give_calendar(alice, timed(9, 17), whole_days(20, 25))
    hide(alice, 12, 13)
    hide(alice, 22, 23, all_day=True)
    assert hours(alice, **{"from": at(9), "to": at(12)}) == [(9, 12)]
    assert hours(alice, **{"from": at(12), "to": at(13)}) == []
    assert hours(alice, **{"from": at(13), "to": at(14)}) == [(13, 17)]

    def found(start, end):
        return [e["start"] for e in events(alice, **{"from": start, "to": end})]

    assert found("2026-01-22T00:00:00-08:00", "2026-01-23T00:00:00-08:00") == []
    assert found("2026-01-23T00:00:00-08:00", "2026-01-24T00:00:00-08:00") == [date(23)]


def test_others_cannot_tell(alice, person):
    """Hiding looks exactly like the owner deleting or moving something in their calendar."""
    mate, coach = person("mate", "M1"), person("coach")
    give_calendar(alice, timed(9, 17), timed(18, 19), whole_days(20, 25))
    viewers = [(mate, "me"), (mate, "squad"), (coach, "squad"), (coach, "all")]
    used = set()

    def seen(expected):
        """Every response has these times and nothing else that depends on what is hidden."""
        for viewer, scope in viewers:
            found = events(viewer, scope, squad="M1")
            if scope == "me":
                assert found == []
                continue
            ids = [e["id"] for e in found]
            assert len(set(ids)) == len(ids) == len(expected)
            assert not used & set(ids), "an id was used twice"
            used.update(ids)
            assert all(ObjectId.is_valid(i) for i in ids)
            assert [e | {"id": ""} for e in found] == [
                {
                    "id": "",
                    "user": {"id": alice.id, "name": "Alice"},
                    "title": "Busy",
                    "notes": None,
                    "start": start,
                    "end": end,
                    "all_day": len(start) == 10,
                    "source": "google",
                    "editable": False,
                }
                for start, end in expected
            ]
            # No id works afterwards, whether its event is whole, split, hidden or shown again
            for event_id in ids:
                for method in ("PATCH", "DELETE"):
                    response = viewer(method, f"/events/{event_id}", json={})
                    assert (response.status_code, response.json()) == (404, {"detail": "Event not found"})

    trip = date(20), date(25)
    everything = [(at(9), at(17)), (at(18), at(19)), trip]
    seen(everything)
    seen(everything)
    own = events(alice)
    records = [hide(alice, 18, 19).json()]
    seen([(at(9), at(17)), trip])
    records.append(hide(alice, 12, 13).json())
    seen([(at(9), at(12)), (at(13), at(17)), trip])
    records.append(hide(alice, 21, 22, all_day=True).json())
    seen([(at(9), at(12)), (at(13), at(17)), (date(20), date(21)), (date(22), date(25))])
    # Nor do the owner's own ids tell others anything
    for event in own + events(alice):
        for viewer in (mate, coach):
            for method in ("PATCH", "DELETE"):
                assert viewer(method, f"/events/{event['id']}", json={}).status_code == 404
    assert hidden_times(mate) == hidden_times(coach) == []
    for record in records:
        alice("DELETE", f"/hidden-times/{record['id']}")
    seen(everything)
    assert events(alice) == own


def test_owner_cannot_edit_synced_events(alice):
    give_calendar(alice, timed(9, 17), timed(18, 19))
    gone = events(alice)[1]["id"]
    hide(alice, 12, 13)
    hide(alice, 18, 19)
    whole = events(alice)
    assert len(whole) == 2
    for method in ("PATCH", "DELETE"):
        for event in whole:
            assert alice(method, f"/events/{event['id']}", json={"title": "x"}).status_code == 403
        assert alice(method, f"/events/{gone}", json={"title": "x"}).status_code == 404
    assert events(alice) == whole


@pytest.mark.parametrize("moment", ["before", "after"])
def test_disconnect_while_events_are_read(alice, person, monkeypatch, moment):
    """Whichever is read first, a disconnect between the two reads must not show what was hidden."""
    mate = person("mate", "M1")
    give_calendar(alice, timed(9, 10))
    hide(alice, 9, 10)
    real = event_routes.hidden_by_connection

    async def racing(*args):
        if moment == "before":
            await anyio.to_thread.run_sync(disconnect, alice)
        result = await real(*args)
        if moment == "after":
            await anyio.to_thread.run_sync(disconnect, alice)
        return result

    monkeypatch.setattr(event_routes, "hidden_by_connection", racing)
    assert events(mate, "squad") == []


def disconnect(person):
    assert person("DELETE", "/calendar/google").status_code == 204


def remove(person):
    coach = Person(person.client, "coach")
    assert coach("DELETE", f"/users/{person.id}/membership").status_code == 204


def test_disconnect_deletes_only_that_calendars_hidden_times(alice, person, db):
    bob = person("bob")
    for owner in (alice, bob):
        give_calendar(owner, timed(9, 10))
        hide(owner, 9, 10)
    give_calendar(alice, timed(9, 10), provider="outlook")
    hide(alice, 9, 10, provider="outlook")
    disconnect(alice)
    assert [h["provider"] for h in hidden_times(alice)] == ["outlook"]
    assert db.hidden_times.count_documents({}) == 2
    give_calendar(alice, timed(9, 10))  # connected again
    assert [e["source"] for e in events(alice)] == ["google"]


def test_removal_deletes_hidden_times(alice, person, db):
    bob = person("bob")
    for owner in (alice, bob):
        give_calendar(owner, timed(9, 10))
        hide(owner, 9, 10)
    give_calendar(alice, timed(9, 10), provider="outlook")
    hide(alice, 9, 10, provider="outlook")
    remove(alice)
    assert [str(h["user_id"]) for h in db.hidden_times.find()] == [bob.id]


@pytest.mark.parametrize("end_connection", [disconnect, remove])
@pytest.mark.parametrize("moment", ["before saving", "after saving"])
def test_hiding_during_a_disconnect_or_removal(alice, db, monkeypatch, end_connection, moment):
    give_calendar(alice, timed(9, 10))
    real = hidden.get_or_insert

    async def racing(*args):
        if moment == "before saving":
            await anyio.to_thread.run_sync(end_connection, alice)
        result = await real(*args)
        if moment == "after saving":
            await anyio.to_thread.run_sync(end_connection, alice)
        return result

    monkeypatch.setattr(hidden, "get_or_insert", racing)
    assert hide(alice, 9, 10).status_code == 404
    assert db.hidden_times.count_documents({}) == 0


def test_leftovers_have_no_effect_and_are_cleaned_up(alice, db):
    """If the API dies halfway through a disconnect, the hidden times are still there."""
    old = give_calendar(alice, timed(9, 10))
    hide(alice, 9, 10)
    db.calendar_connections.delete_one({"_id": old})
    assert hidden_times(alice) == []
    give_calendar(alice, timed(9, 10))
    assert hours(alice) == [(9, 10)]
    disconnect(alice)
    assert db.hidden_times.count_documents({}) == 0


# With real syncs


class FakeGoogleCalendar:
    def __init__(self):
        self.blocks = []

    def __call__(self, request):
        if str(request.url) == Google.TOKEN_URL:
            body = {"access_token": "a", "refresh_token": "r", "scope": Google.SCOPE}
            return httpx.Response(200, json=body)
        if self.blocks is None:
            return httpx.Response(500)
        busy = [{"start": s.isoformat(), "end": e.isoformat()} for s, e in self.blocks]
        return httpx.Response(200, json={"calendars": {"primary": {"busy": busy}}})


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def calendar():
    return FakeGoogleCalendar()


@pytest.fixture
def synced(settings, google, db, clock, calendar):
    """A member with a connected calendar."""
    with TestClient(calendar_app(settings, google, clock, google=calendar)) as client:
        client.db = db
        person = Person(client, "alice", "M1")
        url = person("POST", "/calendar/google/connect").json()["connect_url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        assert person("POST", "/calendar/google/complete", json={"code": "c", "state": state}).status_code == 200
        yield person


def sync(person, clock, **later):
    clock.advance(**(later or {"minutes": 2}))
    return person("POST", "/calendar/google/sync").status_code


def shown(person, clock):
    first, last = clock.now() - timedelta(days=40), clock.now() + timedelta(days=50)
    span = {"from": first.isoformat(), "to": last.isoformat()}
    return [(datetime.fromisoformat(e["start"]), datetime.fromisoformat(e["end"])) for e in events(person, **span)]


def hide_exactly(person, block):
    start, end = (t.isoformat() for t in block)
    body = {"provider": "google", "start": start, "end": end, "all_day": False}
    assert person("POST", "/hidden-times", json=body).status_code == 201


def test_stays_hidden_after_syncs(synced, clock, calendar):
    start = clock.now() + timedelta(days=1)
    party, longer = (start, start + timedelta(hours=2)), (start, start + timedelta(hours=3))
    calendar.blocks = [party]
    sync(synced, clock)
    hide_exactly(synced, party)
    assert shown(synced, clock) == []
    calendar.blocks = [longer]  # Google merged it with the next event
    sync(synced, clock)
    assert shown(synced, clock) == [(party[1], longer[1])]
    calendar.blocks = []  # moved away and back
    sync(synced, clock)
    calendar.blocks = [party]
    sync(synced, clock)
    assert shown(synced, clock) == []


def test_expires_only_when_it_cannot_matter_any_more(synced, clock, calendar, db):
    block = (clock.now() + timedelta(hours=1), clock.now() + timedelta(hours=2))
    calendar.blocks = [block]
    sync(synced, clock)
    hide_exactly(synced, block)

    def expiring():
        return db.hidden_times.count_documents({"expires_at": {"$exists": True}})

    sync(synced, clock, days=6)
    assert expiring() == 0
    calendar.blocks = None  # the calendar fails for weeks, so the old busy time stays stored
    assert sync(synced, clock, days=20) == 502
    assert (expiring(), shown(synced, clock)) == (0, [])

    calendar.blocks = [(block[0] - timedelta(days=1), clock.now())]  # a long event that covers the hidden time
    assert sync(synced, clock) == 200
    assert expiring() == 0
    assert len(shown(synced, clock)) == 2

    calendar.blocks = []
    sync(synced, clock)
    assert expiring() == 1
    assert db.hidden_times.find_one()["expires_at"].replace(tzinfo=UTC) <= clock.now()


def test_expiry_waits_until_it_left_the_window(synced, clock, calendar, db):
    block = (clock.now(), clock.now() + timedelta(hours=1))
    calendar.blocks = [block]
    sync(synced, clock)
    hide_exactly(synced, block)
    calendar.blocks = []  # already gone from the calendar, but it could come back
    for later, expected in ((timedelta(days=7, hours=12), 0), (timedelta(days=1), 1)):
        sync(synced, clock, seconds=later.total_seconds())
        assert db.hidden_times.count_documents({"expires_at": {"$exists": True}}) == expected


def test_expiry_of_all_day_hides(settings, google, db, clock):
    """Dates have no time zone, so the provider can still send a day that has ended in UTC."""
    clock.time = clock.time.replace(hour=0, minute=0, second=0)
    day = clock.time
    calendar = {"value": []}

    def outlook(request):
        if request.url.host == "graph.microsoft.com":
            return httpx.Response(200, json=calendar)
        return httpx.Response(200, json={"access_token": "a", "refresh_token": "r"})

    def graph(time):
        return {"dateTime": time.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}

    trip = {"isAllDay": True, "showAs": "oof", "start": graph(day), "end": graph(day + timedelta(days=1))}
    calendar["value"] = [trip]
    with TestClient(calendar_app(settings, google, clock, outlook=outlook)) as client:
        client.db = db
        alice = Person(client, "alice")
        url = alice("POST", "/calendar/outlook/connect").json()["connect_url"]
        state = parse_qs(urlsplit(url).query)["state"][0]
        alice("POST", "/calendar/outlook/complete", json={"code": "c", "state": state})
        dates = {"start": str(day.date()), "end": str((day + timedelta(days=1)).date())}
        body = {"provider": "outlook", "all_day": True} | dates
        assert alice("POST", "/hidden-times", json=body).status_code == 201

        def state_after(**days):
            clock.time = day + timedelta(days=1, **days)  # counted from the end of the day
            assert alice("POST", "/calendar/outlook/sync").status_code == 200
            assert shown(alice, clock) == []
            return "expires_at" in db.hidden_times.find_one()

        assert state_after(hours=7 * 24 + 12) is False  # a day that ended late, in a western time zone
        assert state_after(hours=8 * 24 + 1) is False  # still sent, so still needed
        calendar["value"] = []
        assert state_after(hours=8 * 24 + 2) is True


def test_indexes(db, client):
    indexes = list(db.hidden_times.index_information().values())
    assert [i["key"] for i in indexes if i.get("unique")] == [
        [("connection_id", 1), ("start", 1), ("end", 1), ("all_day", 1)]
    ]
    assert [(i["key"], i["expireAfterSeconds"]) for i in indexes if "expireAfterSeconds" in i] == [
        ([("expires_at", 1)], 0)
    ]
