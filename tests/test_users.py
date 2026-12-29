from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx
import pytest
from conftest import PROJECT, auth, make_token
from fastapi.testclient import TestClient

from blades.app import create_app
from blades.tokens import TokenVerifier


def test_profile_lifecycle(client, person):
    headers = auth(make_token("alice"))
    for method, path in [("GET", "/me"), ("GET", "/users"), ("GET", "/workouts")]:
        assert client.request(method, path, headers=headers).status_code == 404

    alice = person("alice", picture="https://img.example/a.png")
    assert alice.profile == {
        "id": alice.id,
        "name": "Alice",
        "email": "alice@example.com",
        "email_verified": True,
        "squad": None,
        "squad_chosen": False,
        "role": "athlete",
        "member": True,
        "photo_url": "https://img.example/a.png",
    }
    assert alice("PATCH", "/me", json={"name": "  Al ", "squad": "W1"}).json()["name"] == "Al"
    # A later login keeps what the user chose
    again = alice("PUT", "/me", json={}).json()
    assert again == alice("GET", "/me").json()
    assert (again["name"], again["squad"], again["id"]) == ("Al", "W1", alice.id)
    assert alice("PATCH", "/me", json={}).json() == again
    assert alice("PATCH", "/me", json={"squad": None}).json()["squad"] is None
    given = {"name": "Alice B", "photo_url": "https://img.example/b.png"}
    assert alice("PUT", "/me", json=given).json().items() >= given.items()


def test_squad_chosen(person, db):
    alice, coach = person("alice"), person("coach")
    chosen = lambda: alice("GET", "/me").json()["squad_chosen"]  # noqa: E731
    alice("PATCH", "/me", json={"name": "Al"})
    assert chosen() is False
    # Having no squad is an answer too, and a later login keeps it
    assert alice("PATCH", "/me", json={"squad": None}).json()["squad_chosen"] is True
    assert alice("PUT", "/me", json={}).json()["squad_chosen"] is True

    # People from before this field have answered if they have a squad
    for squad, answered in [("M1", True), (None, False)]:
        db.users.update_one({"firebase_uid": "alice"}, {"$set": {"squad": squad}, "$unset": {"squad_chosen": ""}})
        assert chosen() is answered
    # and still have after clearing it
    assert alice("PATCH", "/me", json={"squad": "M1"}).json()["squad_chosen"] is True
    assert alice("PATCH", "/me", json={"squad": None}).json()["squad_chosen"] is True

    assert next(u for u in coach("GET", "/users").json() if u["id"] == alice.id)["squad_chosen"] is None

    # Someone who was removed and comes back is asked again, whatever they sent in between
    coach("DELETE", f"/users/{alice.id}/membership")
    assert alice("PATCH", "/me", json={"squad": None}).json()["squad_chosen"] is False
    alice("POST", "/join", json={"code": coach("GET", "/invite").json()["code"]})
    assert chosen() is False


def test_name_fallbacks(client):
    def name(uid, body=None, **claims):
        return client.put("/me", headers=auth(make_token(uid, **claims)), json=body).json()["name"]

    assert name("a", {"name": "Given"}) == "Given"
    assert name("b", {"name": "", "photo_url": None}) == "B"
    assert name("c", name=None) == "c"
    assert name("d", name=None, email=None) == "Rower"


def test_long_and_blank_token_names(client):
    def name(uid, **claims):
        return client.put("/me", headers=auth(make_token(uid, **claims))).json()["name"]

    assert name("a", name="x" * 300) == "x" * 100
    assert name("b", name="x" * 99 + "  tail") == "x" * 99
    assert name("c", name="   ") == "c"
    assert name("d", name=None, email="y" * 200 + "@example.com") == "y" * 100


def test_odd_token_photo_is_ignored(person):
    assert person("alice", picture="javascript:alert(1)").profile["photo_url"] is None


def test_emails_are_only_for_their_owner_and_coaches(person):
    a, b, coach = person("a", "M1"), person("b", "M1", email_verified=False), person("coach", "M1")

    def emails(viewer):
        return {u["id"]: (u["email"], u["email_verified"]) for u in viewer("GET", "/users").json()}

    hidden = (None, None)
    assert emails(a) == {a.id: ("a@example.com", True), b.id: hidden, coach.id: hidden}
    assert emails(coach)[b.id] == ("b@example.com", False)
    promoted = coach("PATCH", f"/users/{b.id}/role", json={"role": "coach"}).json()
    assert (promoted["email"], promoted["email_verified"]) == ("b@example.com", False)
    assert emails(b)[a.id] == ("a@example.com", True)


def test_same_name_and_email_are_different_people(person):
    first, second = (person(uid, name="Sam", email="sam@example.com") for uid in ("one", "two"))
    assert first.id != second.id


def test_email_follows_the_token(client, person):
    alice = person("alice")
    body = {"email": "coach@example.com", "role": "coach", "firebase_uid": "bob", "promoted": True}
    assert alice("PUT", "/me", json=body).json()["email"] == "alice@example.com"
    new = client.put("/me", headers=auth(make_token("alice", email="new@example.com"))).json()
    assert (new["id"], new["email"]) == (alice.id, "new@example.com")


def test_concurrent_first_login_creates_one_record(client, db):
    headers = auth(make_token("alice"))
    with ThreadPoolExecutor(20) as pool:
        responses = list(pool.map(lambda _: client.put("/me", headers=headers), range(60)))
    assert {r.status_code for r in responses} == {200}
    assert len({r.json()["id"] for r in responses}) == 1
    assert db.users.count_documents({}) == 1


def test_nobody_can_promote_themselves(person, db):
    alice = person("alice", "M1")
    attempt = {"role": "coach", "promoted": True, "email": "coach@example.com", "email_verified": True}
    assert alice("PUT", "/me", json=attempt).json()["role"] == "athlete"
    assert alice("PATCH", "/me", json=attempt).json()["role"] == "athlete"
    assert alice("PATCH", f"/users/{alice.id}/role", json={"role": "coach"}).status_code == 403
    assert alice("GET", "/me").json()["role"] == "athlete"
    assert alice("GET", "/workouts?scope=all").status_code == 403
    assert db.users.find_one()["promoted"] is False


@pytest.mark.parametrize("verified", [False, None, "true"])
def test_unverified_coach_email_is_an_athlete(person, verified):
    fake = person("fake", email="coach@example.com", email_verified=verified)
    victim = person("victim", "M1")
    assert fake.profile["role"] == "athlete"
    assert fake("GET", "/workouts?scope=all").status_code == 403
    assert fake("PATCH", f"/users/{victim.id}/role", json={"role": "coach"}).status_code == 403
    assert [u["id"] for u in fake("GET", "/users").json()] == [fake.id]


def test_coach_rights_come_from_the_current_token(client, person):
    coach = person("coach", email="Coach@Example.com")
    assert coach.profile["role"] == "coach"
    unverified = auth(make_token("coach", email_verified=False))
    assert client.get("/me", headers=unverified).json()["role"] == "athlete"
    assert client.get("/workouts?scope=all", headers=unverified).status_code == 403


def test_promotion(person):
    coach, bob = person("coach"), person("bob", "M1")

    def set_role(actor, target_id, role):
        return actor("PATCH", f"/users/{target_id}/role", json={"role": role})

    assert set_role(coach, bob.id, "coach").json()["role"] == "coach"
    assert bob("PUT", "/me").json()["role"] == "coach"
    assert bob("GET", "/workouts?scope=all").status_code == 200
    assert set_role(bob, bob.id, "athlete").status_code == 403
    assert set_role(coach, coach.id, "athlete").status_code == 403
    assert set_role(bob, coach.id, "athlete").status_code == 409  # listed in COACH_EMAILS
    assert set_role(coach, bob.id, "athlete").json()["role"] == "athlete"
    assert bob("GET", "/workouts?scope=all").status_code == 403
    assert set_role(coach, "0" * 24, "coach").status_code == 404
    assert set_role(coach, "nope", "coach").status_code == 400
    assert set_role(coach, bob.id, "admin").status_code == 422


def test_users_visibility(person):
    a, b = person("a", "M1"), person("b", "M1")
    c, loner, other_loner = person("c", "W1"), person("loner"), person("other")
    coach = person("coach")

    def seen_by(viewer):
        return {u["id"] for u in viewer("GET", "/users").json()}

    assert seen_by(a) == {a.id, b.id}
    assert seen_by(c) == {c.id}
    assert seen_by(loner) == {loner.id}
    assert seen_by(coach) == {a.id, b.id, c.id, loner.id, other_loner.id, coach.id}


@pytest.mark.parametrize(
    "method, body",
    [
        ("PATCH", {"squad": "M9"}),
        ("PATCH", {"squad": ""}),
        ("PATCH", {"name": ""}),
        ("PATCH", {"name": None}),
        ("PATCH", {"name": "x" * 101}),
        ("PUT", {"name": 5}),
        ("PUT", {"photo_url": "javascript:alert(1)"}),
    ],
)
def test_validation(person, method, body):
    response = person("alice")(method, "/me", json=body)
    assert response.status_code == 422
    assert {"type", "loc", "msg"} == set(response.json()["detail"][0])


def test_starts_on_the_old_database(settings, new_db, google):
    db, settings = new_db, replace(settings, db_name=new_db.name)
    db.users.create_index("email", unique=True)
    db.users.create_index("name", unique=True)
    old = [{"name": n, "email": f"{n}@example.com", "password": "secret", "squad": "M1"} for n in ("Alice", "Bob")]
    db.users.insert_many(old)
    db.workouts.insert_one({"user": old[0], "squad": "M1", "date": "2025-01-01", "sport": "Row", "duration": 5})
    old_event = {"name": "Alice", "squad": "M1", "date": "2026-01-10", "start_time": "09:00", "end_time": "10:00"}
    db.busy_events.insert_many([old_event, {"title": "secret", "start_time": None}])

    for _ in range(2):  # a second start must work too
        app = create_app(settings)
        app.state.verifier = TokenVerifier(PROJECT, transport=httpx.MockTransport(google))
        with TestClient(app) as client:
            for uid in ("alice", "alice2"):  # both named and addressed like the old record
                headers = auth(make_token(uid, name="Alice", email="Alice@example.com"))
                assert client.put("/me", headers=headers).status_code == 200
            coach = auth(make_token("coach"))
            client.put("/me", headers=coach)
            code = client.get("/invite", headers=coach).json()
            for uid in ("alice", "alice2"):
                assert client.post("/join", headers=auth(make_token(uid)), json=code).status_code == 200
            assert client.patch("/me", headers=headers, json={"squad": "M1"}).status_code == 200
            # Old records have no owner, so nobody sees them
            for viewer in (headers, coach):
                assert "secret" not in client.get("/users", headers=viewer).text
                assert client.get("/workouts?scope=squad&squad=M1", headers=viewer).json() == []
            assert client.get("/workouts?scope=all", headers=coach).json() == []
            events = "/events?from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z&scope=all"
            assert client.get(events, headers=coach).json() == []
            assert len(client.get("/users", headers=coach).json()) == 3
            old_url = f"/users/{old[0]['_id']}/role"
            assert client.patch(old_url, headers=coach, json={"role": "coach"}).status_code == 404

    unique = [i["key"] for i in db.users.index_information().values() if i.get("unique")]
    assert unique == [[("firebase_uid", 1)]]
    assert db.users.count_documents({"password": "secret"}) == 2  # kept, not deleted
