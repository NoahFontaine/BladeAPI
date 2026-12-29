import logging
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from conftest import SOME_ID, auth, make_token, routes, with_ids

from blades import club

RANGE = "from=2026-01-01T00:00:00Z&to=2026-02-01T00:00:00Z"
EVENT = {"start": "2026-01-10T09:00:00Z", "end": "2026-01-10T10:00:00Z", "all_day": False}
WRONG = "AAAAA-AAAAA"

PUBLIC = {("GET", "/"), ("GET", "/health"), ("GET", "/ready")}
BEFORE_JOINING = {("GET", "/me"), ("PUT", "/me"), ("PATCH", "/me"), ("POST", "/join")}


@pytest.fixture
def coach(person):
    return person("coach", member=False)


@pytest.fixture
def newcomer(person):
    return person("new", member=False)


def join(person, code):
    return person("POST", "/join", json={"code": code})


def invite(coach):
    return coach("GET", "/invite").json()["code"]


def test_every_route_needs_membership(client, newcomer):
    @client.app.get("/added-later")
    async def added_later():
        return "secret"

    walked = set(routes(client.app)) - PUBLIC - BEFORE_JOINING
    assert ("GET", "/added-later") in walked and len(walked) > 15
    for method, path in walked:
        response = newcomer(method, with_ids(path), json=None if method == "GET" else {})
        assert response.status_code == 403, (method, path)
        assert response.json() == {"detail": "Enter your club's invite code first"}
        assert client.request(method, with_ids(path)).status_code == 401, (method, path)

    assert newcomer.profile["member"] is False
    assert newcomer("GET", "/me").json()["member"] is False
    assert newcomer("PATCH", "/me", json={"name": "Newbie"}).json()["name"] == "Newbie"
    assert newcomer("PATCH", "/me", json={"name": "Sly", "squad": "M1"}).status_code == 403
    assert newcomer("PUT", "/me", json={"member": True, "squad": "M1"}).json()["member"] is False
    me = newcomer("PATCH", "/me", json={"member": True}).json()
    assert (me["name"], me["member"], me["squad"]) == ("Newbie", False, None)


def test_join(coach, newcomer, db):
    code = invite(coach)
    assert re.fullmatch(r"[A-HJKMNP-Z2-9]{5}-[A-HJKMNP-Z2-9]{5}", code)
    assert invite(coach) == code
    wrong = join(newcomer, WRONG)
    assert (wrong.status_code, wrong.json()["detail"]) == (403, "That invite code isn't right")
    for bad in ("", "-", code[:-1], code + "A"):
        assert join(newcomer, bad).status_code == 403
    assert join(newcomer, None).status_code == join(newcomer, "A" * 101).status_code == 422

    joined = join(newcomer, code)
    assert joined.status_code == 200
    assert joined.json() == newcomer.profile | {"member": True}
    assert newcomer("GET", "/workouts").status_code == 200
    assert join(newcomer, "anything").json() == joined.json()  # already a member
    assert newcomer("PUT", "/me").json()["member"] is True


def test_code_ignores_case_spaces_and_dashes(coach, person):
    code = invite(coach)
    plain = code.replace("-", "")
    for n, typed in enumerate([plain, code.lower(), f"  {' '.join(plain)}\n", code.replace("-", "\u2013")]):
        assert join(person(f"p{n}", member=False), typed).status_code == 200, typed


def test_only_coaches_handle_the_code(person):
    athlete = person("athlete")
    assert athlete("GET", "/invite").status_code == 403
    assert athlete("POST", "/invite/rotate").status_code == 403
    assert athlete("DELETE", f"/users/{SOME_ID}/membership").status_code == 403


def test_concurrent_first_use_makes_one_code(coach, db):
    with ThreadPoolExecutor(20) as pool:
        codes = set(pool.map(lambda _: invite(coach), range(40)))
    assert len(codes) == 1
    assert db.club.count_documents({}) == 1


def test_replacing_the_code(coach, person):
    old = invite(coach)
    early, late = person("early", member=False), person("late", member=False)
    join(early, old)
    new = coach("POST", "/invite/rotate").json()["code"]
    assert new != old
    assert invite(coach) == new
    assert join(late, old).status_code == 403
    assert join(late, new).status_code == 200
    assert early("GET", "/workouts").status_code == 200


def test_rotating_before_first_use(coach):
    assert coach("POST", "/invite/rotate").json()["code"] == invite(coach)


def test_try_limit(coach, newcomer, person, db):
    code = invite(coach)
    with ThreadPoolExecutor(20) as pool:
        codes = [r.status_code for r in pool.map(lambda _: join(newcomer, WRONG), range(40))]
    assert sorted(codes) == [403] * 10 + [429] * 30
    assert join(newcomer, code).status_code == 429  # even the right one
    assert join(person("other", member=False), code).status_code == 200  # counted per person

    tries = [datetime.now(UTC) - timedelta(minutes=61)] * 9 + [datetime.now(UTC)]
    db.users.update_one({"firebase_uid": "new"}, {"$set": {"join_tries": tries}})
    assert [join(newcomer, WRONG).status_code for _ in range(10)] == [403] * 9 + [429]
    db.users.update_one({"firebase_uid": "new"}, {"$set": {"join_tries": tries[:9]}})
    assert join(newcomer, code).status_code == 200


def test_code_is_compared_in_constant_time(coach, newcomer, monkeypatch):
    compared, real = [], secrets.compare_digest
    monkeypatch.setattr(club.secrets, "compare_digest", lambda a, b: compared.append((a, b)) or real(a, b))
    code = invite(coach)
    assert join(newcomer, WRONG).status_code == 403
    assert join(newcomer, code).status_code == 200
    stored = code.replace("-", "").encode()
    assert compared == [(b"AAAAAAAAAA", stored), (stored, stored)]


def test_code_is_never_logged(coach, newcomer, caplog):
    caplog.set_level(logging.INFO)
    codes = [invite(coach), coach("POST", "/invite/rotate").json()["code"]]
    replies = [join(newcomer, code).status_code for code in codes]
    assert replies == [403, 200]
    for code in codes:
        assert code not in caplog.text
        assert code.replace("-", "") not in caplog.text


def test_listed_coaches_need_no_code(client, coach, person, db):
    assert (coach.profile["role"], coach.profile["member"]) == ("coach", True)
    assert coach("GET", "/users").status_code == 200

    # Someone who verifies their email after signing up becomes one on the next request
    claims = {"email": "coach@example.com"}
    late = person("late", member=False, email_verified=False, **claims)
    assert late("GET", "/invite").status_code == 403
    verified = auth(make_token("late", **claims))
    assert client.get("/invite", headers=verified).status_code == 200
    assert late.id in {u["id"] for u in coach("GET", "/users").json()}


def test_newcomers_are_invisible_and_cannot_be_promoted(coach, newcomer):
    assert newcomer.id not in {u["id"] for u in coach("GET", "/users").json()}
    for role in ("coach", "athlete"):
        assert coach("PATCH", f"/users/{newcomer.id}/role", json={"role": role}).status_code == 404
    assert coach("DELETE", f"/users/{newcomer.id}/membership").status_code == 404


def test_removed_member(coach, person, db):
    alice, mate = person("alice", "M1"), person("mate", "M1")
    workout = alice.add_workout().json()["id"]
    event = alice("POST", "/events", json=EVENT).json()["id"]
    alice_id = db.users.find_one({"firebase_uid": "alice"})["_id"]
    busy = {"_id": alice_id, "start": datetime(2026, 1, 11, 9), "end": datetime(2026, 1, 11, 10), "all_day": False}
    db.calendar_connections.insert_one({"user_id": alice_id, "provider": "google", "busy": [busy]})

    def seen():
        """What the squad and the coach see of Alice."""
        return [
            sum(alice.id in (item["id"], item.get("user", {}).get("id")) for item in viewer("GET", path).json())
            for viewer, scope in ((mate, "squad"), (coach, "all"))
            for path in ("/users", f"/workouts?scope={scope}", f"/events?scope={scope}&{RANGE}")
        ]

    assert seen() == [1, 1, 2] * 2
    assert coach("DELETE", f"/users/{alice.id}/membership").status_code == 204
    assert seen() == [0, 0, 0] * 2
    assert coach("GET", "/workouts?scope=squad&squad=M1").json() == []

    for path in ("/users", "/workouts", "/workouts?scope=squad", f"/events?{RANGE}", "/calendar/connections"):
        assert alice("GET", path).status_code == 403, path
    assert alice("POST", "/calendar/google/sync").status_code == 403
    assert alice.add_workout().status_code == 403
    assert alice("PATCH", "/me", json={"squad": "M1"}).status_code == 403
    me = alice("PUT", "/me").json()
    assert (me["member"], me["squad"], me["role"]) == (False, None, "athlete")
    for url in (f"/workouts/{workout}", f"/events/{event}"):
        assert mate("DELETE", url).status_code == coach("DELETE", url).status_code == 404
    assert coach("DELETE", f"/users/{alice.id}/membership").status_code == 404

    # Their own data, though not their synced calendar, was kept and is there again when they come back
    assert join(alice, invite(coach)).status_code == 200
    assert [w["id"] for w in alice.workouts()] == [workout]
    assert [e["id"] for e in alice("GET", f"/events?{RANGE}").json()] == [event]


def test_removed_promoted_coach(coach, person):
    bob = person("bob")
    coach("PATCH", f"/users/{bob.id}/role", json={"role": "coach"})
    assert bob("GET", "/invite").status_code == 200
    assert coach("DELETE", f"/users/{bob.id}/membership").status_code == 204
    assert bob("GET", "/invite").status_code == 403
    assert bob("GET", "/workouts?scope=all").status_code == 403
    assert bob("PATCH", f"/users/{coach.id}/role", json={"role": "athlete"}).status_code == 403
    join(bob, invite(coach))  # coming back does not bring the promotion back
    assert bob("GET", "/me").json()["role"] == "athlete"
    assert bob("GET", "/invite").status_code == 403


def test_who_cannot_be_removed(coach, person):
    bob = person("bob")
    coach("PATCH", f"/users/{bob.id}/role", json={"role": "coach"})
    assert bob("DELETE", f"/users/{bob.id}/membership").status_code == 409
    assert bob("DELETE", f"/users/{coach.id}/membership").status_code == 409  # listed in COACH_EMAILS
    assert bob("DELETE", f"/users/{SOME_ID}/membership").status_code == 404
    assert bob("DELETE", "/users/nope/membership").status_code == 400
