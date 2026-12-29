from concurrent.futures import ThreadPoolExecutor

import pytest


def ids(workouts):
    return {w["id"] for w in workouts}


def test_create_list_delete(person):
    alice = person("alice", "M1")
    full = {"intensity": "low", "distance": 12000, "notes": "windy"}
    response = alice.add_workout(**full)
    assert response.status_code == 201
    workout = response.json()
    assert workout == full | {
        "id": workout["id"],
        "user": {"id": alice.id, "name": "Alice"},
        "squad": "M1",
        "date": "2026-01-10",
        "sport": "Row",
        "type": "UT2",
        "duration": 60,
        "source": "manual",
        "activity_name": None,
    }
    assert alice.workouts() == [workout]
    minimal = alice.add_workout(date="2026-01-12").json()
    assert (minimal["intensity"], minimal["distance"], minimal["notes"]) == (None, None, None)

    deleted = alice("DELETE", f"/workouts/{workout['id']}")
    assert (deleted.status_code, deleted.content) == (204, b"")
    assert alice("DELETE", f"/workouts/{workout['id']}").status_code == 404
    assert alice("DELETE", "/workouts/nope").status_code == 400
    assert alice.workouts() == [minimal]


def test_newest_first_limit_and_renames(person):
    alice = person("alice")
    for date in ("2026-01-02", "2026-03-01", "2025-12-31"):
        alice.add_workout(date=date)
    alice("PATCH", "/me", json={"name": "New"})
    assert [w["date"] for w in alice.workouts()] == ["2026-03-01", "2026-01-02", "2025-12-31"]
    assert [w["date"] for w in alice.workouts("?limit=1")] == ["2026-03-01"]
    assert alice.workouts()[0]["user"]["name"] == "New"
    for query in ("limit=0", "limit=1001", "limit=x", "scope=everyone"):
        assert alice("GET", f"/workouts?{query}").status_code == 422


def test_owner_comes_from_the_token(person):
    alice, bob = person("alice", "M1"), person("bob", "W1")
    forged = alice.add_workout(user={"id": bob.id, "name": "Bob"}, user_id=bob.id, squad="W1", id="x").json()
    assert (forged["user"]["id"], forged["squad"]) == (alice.id, "M1")
    assert bob.workouts() == bob.workouts("?scope=squad") == []


def test_visibility(person):
    a, b, c = person("a", "M1"), person("b", "M1"), person("c", "W1")
    loner, other_loner = person("loner"), person("other")
    coach = person("coach")
    wa, wb, wc, wl, wo = (p.add_workout().json()["id"] for p in (a, b, c, loner, other_loner))

    assert ids(a.workouts()) == {wa}
    assert ids(a.workouts("?scope=squad")) == {wa, wb}
    for squad in ("W1", "nonsense", ""):  # ignored for athletes
        assert ids(a.workouts(f"?scope=squad&squad={squad}")) == {wa, wb}
    assert ids(a.workouts("?squad=W1")) == {wa}
    for squad in ("", "&squad=M1"):  # no squad does not mean "everyone without a squad"
        assert ids(loner.workouts("?scope=squad" + squad)) == {wl}
    for athlete in (a, loner):
        assert athlete("GET", "/workouts?scope=all").status_code == 403

    assert ids(coach.workouts("?scope=all")) == {wa, wb, wc, wl, wo}
    assert ids(coach.workouts("?scope=squad&squad=W1")) == {wc}
    assert coach.workouts() == coach.workouts("?scope=squad") == []
    assert coach("GET", "/workouts?scope=squad&squad=M9").status_code == 400


def test_only_the_owner_can_delete(person):
    owner = person("owner", "M1")
    workout = owner.add_workout().json()["id"]
    expected = {"mate": ("M1", 403), "stranger": ("W1", 404), "loner": (None, 404), "coach": (None, 403)}
    for uid, (squad, status) in expected.items():
        assert person(uid, squad)("DELETE", f"/workouts/{workout}").status_code == status, uid
    assert ids(owner.workouts()) == {workout}

    # Neither side having a squad is not a shared squad
    loners = person("loner1").add_workout().json()["id"]
    assert person("loner2")("DELETE", f"/workouts/{loners}").status_code == 404


@pytest.mark.parametrize(
    "bad",
    [
        {"date": "2026-02-30"},
        {"date": "20260110"},
        {"date": "10/01/2026"},
        {"date": "2026-01-10T00:00:00Z"},
        {"date": None},
        {"duration": 0},
        {"duration": -5},
        {"duration": 1.5},
        {"duration": "60"},
        {"duration": True},
        {"duration": 10**30},
        {"distance": -1},
        {"distance": "far"},
        {"sport": " "},
        {"type": None},
        {"notes": "x" * 5001},
    ],
    ids=str,
)
def test_validation(person, db, bad):
    assert person("alice").add_workout(**bad).status_code == 422
    assert db.workouts.count_documents({}) == 0


@pytest.mark.parametrize("raw", ['"distance": NaN', '"distance": 1e999', '"notes": "\\ud800"', '"x": ', '"duration": NaN'])
def test_odd_json_is_a_422_not_a_crash(person, raw):
    alice = person("alice")
    body = '{"date": "2026-01-10", "sport": "Row", "type": "UT2", "duration": 60, %s}' % raw
    response = alice.client.post(
        "/workouts", headers=alice.headers | {"Content-Type": "application/json"}, content=body
    )
    assert response.status_code == 422


def test_missing_fields(person):
    response = person("alice")("POST", "/workouts", json={})
    assert {e["loc"][-1] for e in response.json()["detail"]} == {"date", "sport", "type", "duration"}


CLIENT_ID = "3f2b8c1e-5a47-4d0b-9f62-7c1d2e3a4b5c"


def test_repeating_a_client_id_returns_the_first_workout(person):
    alice, bob = person("alice"), person("bob")
    first = alice.add_workout(client_id=CLIENT_ID)
    again = alice.add_workout(client_id=CLIENT_ID.upper(), duration=99)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert "client_id" not in first.json()

    other = bob.add_workout(client_id=CLIENT_ID)
    assert other.status_code == 201
    assert other.json()["user"]["id"] == bob.id
    # Without a client_id every request is a new workout
    assert [alice.add_workout(client_id=None).status_code for _ in range(2)] == [201, 201]
    assert len(alice.workouts()) == 3
    assert alice.add_workout(client_id="nope").status_code == 422


def test_concurrent_repeats_create_one_workout(person):
    alice = person("alice")
    with ThreadPoolExecutor(20) as pool:
        responses = list(pool.map(lambda _: alice.add_workout(client_id=CLIENT_ID), range(40)))
    assert sorted(r.status_code for r in responses) == [200] * 39 + [201]
    assert len({r.json()["id"] for r in responses}) == len(alice.workouts()) == 1
