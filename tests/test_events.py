from concurrent.futures import ThreadPoolExecutor

import anyio
import pytest

from blades import events

JANUARY = {"from": "2026-01-01T00:00:00Z", "to": "2026-02-01T00:00:00Z"}
TIMED = {"title": "Dentist", "notes": "secret", "start": "2026-01-10T09:00:00Z", "end": "2026-01-10T10:00:00Z", "all_day": False}
ALL_DAY = {"title": "Trip", "start": "2026-01-10", "end": "2026-01-12", "all_day": True}
CLIENT_ID = "3f2b8c1e-5a47-4d0b-9f62-7c1d2e3a4b5c"


def add(person, base=TIMED, **fields):
    response = person("POST", "/events", json=base | fields)
    assert response.status_code == 201, response.text
    return response.json()


def listed(person, **params):
    response = person("GET", "/events", params=JANUARY | params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(events):
    return {e["id"] for e in events}


def test_create_edit_delete(person):
    alice = person("alice")
    event = add(alice)
    owner = {"id": alice.id, "name": "Alice"}
    assert event == TIMED | {"id": event["id"], "user": owner, "source": "manual", "editable": True}
    assert listed(alice) == [event]

    def patch(**changes):
        return alice("PATCH", f"/events/{event['id']}", json=changes)

    assert patch(title="Doctor").json() == event | {"title": "Doctor"}
    assert patch(end="2026-01-10T13:00:00+02:00").json()["end"] == "2026-01-10T11:00:00Z"
    assert patch(notes=None).json()["notes"] is None
    assert patch(start="2026-01-10", end="2026-01-11", all_day=True).json()["end"] == "2026-01-11"
    ignored = {"source": "google", "user_id": "x", "id": "x", "editable": False}
    assert patch(**ignored).json()["source"] == "manual"
    for bad in (
        {"end": "2026-01-10"},
        {"all_day": False},
        {"start": None},
        {"start": "2026-01-10T09:00:00Z"},
        {"title": 5},
    ):
        response = patch(**bad)
        assert response.status_code == 422, bad
        assert response.json()["detail"][0]["loc"][0] == "body"
    assert alice("PATCH", "/events/nope", json={}).status_code == 400

    assert alice("DELETE", f"/events/{event['id']}").status_code == 204
    assert alice("DELETE", f"/events/{event['id']}").status_code == 404
    assert patch(title="x").status_code == 404
    assert listed(alice) == []


def test_times_are_stored_as_utc(person, db):
    alice = person("alice")
    event = add(alice, start="2026-01-10T23:30:00-05:00", end="2026-01-11T12:00:00.123456+05:30")
    assert (event["start"], event["end"]) == ("2026-01-11T04:30:00Z", "2026-01-11T06:30:00.123000Z")
    assert listed(alice) == [event]
    assert db.events.find_one()["start"].isoformat() == "2026-01-11T04:30:00"


def test_blank_title_is_busy(person):
    alice = person("alice")
    assert add(alice, title=" ")["title"] == add(alice, title=None)["title"] == "Busy"


@pytest.mark.parametrize(
    "bad",
    [
        {"start": "2026-01-10T09:00:00"},
        {"start": "2026-01-10"},
        {"start": 1767225600},
        {"start": "1767225600"},
        {"start": "soon"},
        {"start": "0001-01-01T00:00:00+14:00"},
        {"end": "9999-12-31T23:59:59-14:00"},
        {"end": TIMED["start"]},
        {"end": "2026-01-10T09:00:00.0001Z"},
        {"end": "2026-01-10T10:00:00+05:00"},
        {"all_day": True},
        {"all_day": "false"},
        {"all_day": None},
        {"title": "x" * 201},
        {"notes": "x" * 5001},
        {"client_id": "nope"},
        ALL_DAY | {"end": "2026-01-10"},
        ALL_DAY | {"start": "2026-02-30"},
        ALL_DAY | {"start": "2026-01-09T00:00:00Z"},
    ],
    ids=str,
)
def test_validation(person, db, bad):
    assert person("alice")("POST", "/events", json=TIMED | bad).status_code == 422
    assert db.events.count_documents({}) == 0


def test_overlap(person):
    alice = person("alice")
    timed, all_day = add(alice)["id"], add(alice, ALL_DAY)["id"]

    def found(start, end):
        return ids(listed(alice, **{"from": start, "to": end}))

    assert found("2026-01-10T09:30:00Z", "2026-01-10T09:31:00Z") == {timed, all_day}  # inside both
    assert found("2026-01-10T08:00:00Z", "2026-01-10T09:00:00Z") == {all_day}  # touching is not overlapping
    assert found("2026-01-10T10:00:00Z", "2026-01-10T11:00:00Z") == {all_day}
    assert found("2026-01-11T23:00:00Z", "2026-01-13T00:00:00Z") == {all_day}
    assert found("2026-01-12T00:00:00Z", "2026-01-13T00:00:00Z") == set()  # the end date is exclusive
    # All-day dates follow the offset of the request
    assert found("2026-01-12T00:00:00+13:00", "2026-01-13T00:00:00+13:00") == set()
    assert found("2026-01-11T00:00:00-08:00", "2026-01-12T00:00:00-08:00") == {all_day}
    assert found("2026-01-09T00:00:00-08:00", "2026-01-10T00:00:00-08:00") == set()


def test_range_checks(person):
    alice = person("alice")

    def status(**params):
        return alice("GET", "/events", params=params).status_code

    start = "2026-01-01T00:00:00Z"
    assert status(**{"from": start, "to": "2026-04-11T00:00:00Z"}) == 200  # exactly 100 days
    assert status(**{"from": start, "to": "2026-04-11T00:00:01Z"}) == 400
    assert status(**{"from": start, "to": start}) == 400
    assert status(**{"from": start}) == status(to=start) == 422
    assert status(**{"from": "2026-01-01T00:00:00", "to": "2026-01-02T00:00:00Z"}) == 422
    assert status(**{"from": "0001-01-01T00:00:00+14:00", "to": start}) == 422


def test_scope_and_masking(person):
    a, b, c = person("a", "M1"), person("b", "M1"), person("c", "W1")
    loner, other_loner, coach = person("loner"), person("other"), person("coach")
    everyone = (a, b, c, loner, other_loner)
    ea, eb, ec, el, eo = (add(p)["id"] for p in everyone)

    assert ids(listed(a)) == {ea}
    assert ids(listed(a, scope="squad")) == ids(listed(a, scope="squad", squad="W1")) == {ea, eb}
    assert ids(listed(loner, scope="squad")) == ids(listed(loner, scope="squad", squad="M1")) == {el}
    assert a("GET", "/events", params=JANUARY | {"scope": "all"}).status_code == 403
    assert ids(listed(coach, scope="all")) == {ea, eb, ec, el, eo}
    assert ids(listed(coach, scope="squad", squad="W1")) == {ec}
    assert coach("GET", "/events", params=JANUARY | {"scope": "squad", "squad": "M9"}).status_code == 400

    for viewer in (a, coach):
        scope = "all" if viewer is coach else "squad"
        for event in listed(viewer, scope=scope):
            if event["user"]["id"] == viewer.id:
                assert (event["title"], event["notes"], event["editable"]) == ("Dentist", "secret", True)
            else:
                assert (event["title"], event["notes"], event["editable"]) == ("Busy", None, False)
    assert "secret" not in coach("GET", "/events", params=JANUARY | {"scope": "all"}).text


def test_changing_squad_moves_events_at_once(person):
    a, old_mate, new_mate = person("a", "M1"), person("old", "M1"), person("new", "W1")
    event = add(a)["id"]
    assert ids(listed(old_mate, scope="squad")) == {event}
    a("PATCH", "/me", json={"squad": "W1"})
    assert listed(old_mate, scope="squad") == []
    assert old_mate("DELETE", f"/events/{event}").status_code == 404
    assert ids(listed(new_mate, scope="squad")) == {event}
    a("PATCH", "/me", json={"squad": None})
    assert listed(new_mate, scope="squad") == []


def test_only_the_owner_can_change_events(person):
    owner = person("owner", "M1")
    url = f"/events/{add(owner)['id']}"
    expected = {"mate": ("M1", 403), "stranger": ("W1", 404), "loner": (None, 404), "coach": (None, 403)}
    for uid, (squad, status) in expected.items():
        other = person(uid, squad)
        for response in (other("PATCH", url, json={"title": "x"}), other("DELETE", url)):
            assert response.status_code == status, uid
            assert "Dentist" not in response.text
    assert listed(owner)[0]["title"] == "Dentist"


def test_client_id(person):
    alice, bob = person("alice"), person("bob")
    with ThreadPoolExecutor(20) as pool:
        body = TIMED | {"client_id": CLIENT_ID}
        responses = list(pool.map(lambda _: alice("POST", "/events", json=body), range(40)))
    assert sorted(r.status_code for r in responses) == [200] * 39 + [201]
    assert len({r.text for r in responses}) == 1
    assert add(bob, client_id=CLIENT_ID)["user"]["id"] == bob.id
    assert len(listed(alice)) == len(listed(bob)) == 1


def run_import(person, *events):
    response = person("POST", "/events/import", json={"events": list(events)})
    assert response.status_code == 200, response.text
    return response.json()


def test_import(person):
    alice, bob = person("alice"), person("bob")
    one, two = TIMED | {"uid": "one"}, ALL_DAY | {"uid": "two"}
    assert run_import(alice, one, two) == {"imported": 2, "updated": 0}
    assert run_import(alice, one | {"title": "Moved"}, TIMED | {"uid": "three"}) == {"imported": 1, "updated": 1}
    assert run_import(alice, one, one | {"title": "Last"}) == {"imported": 0, "updated": 1}
    assert run_import(alice) == {"imported": 0, "updated": 0}
    events = listed(alice)
    assert sorted(e["title"] for e in events) == ["Dentist", "Last", "Trip"]
    assert {(e["source"], e["editable"]) for e in events} == {("import", True)}
    assert run_import(bob, one) == {"imported": 1, "updated": 0}

    url = f"/events/{events[0]['id']}"
    assert alice("PATCH", url, json={"title": "Mine"}).json()["source"] == "import"
    assert alice("DELETE", url).status_code == 204


def test_import_cuts_long_texts_and_rejects_bad_ones_whole(person):
    alice = person("alice")
    run_import(alice, TIMED | {"uid": "1", "title": "t" * 900, "notes": "n" * 9000})
    event = listed(alice)[0]
    assert (len(event["title"]), len(event["notes"])) == (200, 5000)

    def status(events):
        return alice("POST", "/events/import", json={"events": events}).status_code

    assert status([TIMED | {"uid": "2"}, TIMED | {"uid": "3", "end": TIMED["start"]}]) == 422
    assert status([TIMED]) == status([TIMED | {"uid": ""}]) == 422
    assert status([TIMED | {"uid": str(n)} for n in range(1001)]) == 422
    assert len(listed(alice)) == 1


def test_concurrent_imports_do_not_duplicate(person):
    alice = person("alice")
    batch = [TIMED | {"uid": str(n)} for n in range(100)]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: run_import(alice, *batch), range(8)))
    assert len(listed(alice)) == 100
    assert sum(r["imported"] for r in results) == 100
    assert sum(r["updated"] for r in results) == 700


def before_saving(monkeypatch, action):
    """Run `action` after a PATCH has read the event and before it writes."""
    real = events.editable_event

    async def read_then_act(*args):
        event = await real(*args)
        monkeypatch.setattr(events, "editable_event", real)
        await anyio.to_thread.run_sync(action)
        return event

    monkeypatch.setattr(events, "editable_event", read_then_act)


def test_simultaneous_edits_of_different_fields_are_both_kept(person, monkeypatch):
    alice = person("alice")
    url = f"/events/{add(alice)['id']}"
    notes_and_end = {"notes": "new notes", "end": "2026-01-10T12:00:00Z"}
    before_saving(monkeypatch, lambda: alice("PATCH", url, json=notes_and_end))
    response = alice("PATCH", url, json={"title": "New title"})
    assert response.status_code == 200
    assert response.json() == listed(alice)[0]
    assert response.json().items() >= (notes_and_end | {"title": "New title"}).items()


def test_simultaneous_time_edits_conflict(person, monkeypatch):
    alice = person("alice")
    url = f"/events/{add(alice)['id']}"  # 9:00 to 10:00
    before_saving(monkeypatch, lambda: alice("PATCH", url, json={"end": "2026-01-10T09:30:00Z"}))
    # Valid against the old end, but not against the new one
    assert alice("PATCH", url, json={"start": "2026-01-10T09:45:00Z"}).status_code == 409
    [event] = listed(alice)
    assert (event["start"], event["end"]) == ("2026-01-10T09:00:00Z", "2026-01-10T09:30:00Z")
