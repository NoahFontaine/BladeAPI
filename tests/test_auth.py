import time

import jwt
import pytest
from conftest import KEY, OTHER_KEY, PROJECT, auth, make_token, routes, with_ids
from fastapi.testclient import TestClient
from pymongo import AsyncMongoClient

import blades.app
from blades.app import create_app
from blades.config import Settings
from blades.providers import configured_providers
from blades.tokens import TokenVerifier

PUBLIC = {("GET", "/"), ("GET", "/health"), ("GET", "/ready")}


def bad_tokens():
    now = int(time.time())
    payload = jwt.decode(make_token(), options={"verify_signature": False})
    return {
        "garbage": "garbage",
        "three garbage parts": "a.b.c",
        "expired": make_token(exp=now - 60, iat=now - 4000),
        "wrong audience": make_token(aud="other-project"),
        "wrong issuer": make_token(iss="https://securetoken.google.com/other-project"),
        "wrong signature": make_token(key=OTHER_KEY),
        "unknown key id": make_token(kid="key-2"),
        "issued in the future": make_token(iat=now + 600),
        "no expiry": make_token(exp=None),
        "no sub": make_token(uid=None),
        "empty sub": make_token(uid=""),
        "unsigned": jwt.encode(payload, None, "none"),
        "unsigned with key id": jwt.encode(payload, None, "none", headers={"kid": "key-1"}),
        "HS256": jwt.encode(payload, "x" * 32, "HS256", headers={"kid": "key-1"}),
    }


def test_expected_routes_exist(client):
    assert set(routes(client.app)) == PUBLIC | {
        ("PUT", "/me"),
        ("GET", "/me"),
        ("PATCH", "/me"),
        ("GET", "/users"),
        ("PATCH", "/users/{user_id}/role"),
        ("DELETE", "/users/{user_id}/membership"),
        ("POST", "/join"),
        ("GET", "/invite"),
        ("POST", "/invite/rotate"),
        ("GET", "/workouts"),
        ("POST", "/workouts"),
        ("DELETE", "/workouts/{workout_id}"),
        ("GET", "/events"),
        ("POST", "/events"),
        ("POST", "/events/import"),
        ("PATCH", "/events/{event_id}"),
        ("DELETE", "/events/{event_id}"),
        ("GET", "/hidden-times"),
        ("POST", "/hidden-times"),
        ("DELETE", "/hidden-times/{hidden_id}"),
        ("GET", "/calendar/connections"),
        ("POST", "/calendar/{provider}/connect"),
        ("POST", "/calendar/{provider}/complete"),
        ("POST", "/calendar/{provider}/sync"),
        ("DELETE", "/calendar/{provider}"),
        ("GET", "/fitness/connections"),
        ("GET", "/fitness/hidden-workouts"),
        ("PUT", "/fitness/hidden-workouts/{workout_id}"),
        ("DELETE", "/fitness/hidden-workouts/{workout_id}"),
        ("POST", "/fitness/{provider}/connect"),
        ("POST", "/fitness/{provider}/complete"),
        ("POST", "/fitness/{provider}/sync"),
        ("PATCH", "/fitness/{provider}"),
        ("DELETE", "/fitness/{provider}"),
    }


@pytest.mark.parametrize("bad", [None, *bad_tokens()])
def test_every_protected_route_rejects_bad_tokens(client, db, bad):
    headers = {} if bad is None else auth(bad_tokens()[bad])
    for method, path in set(routes(client.app)) - PUBLIC:
        response = client.request(method, with_ids(path), headers=headers, json={} if method != "GET" else None)
        assert response.status_code == 401, (method, path)
        assert isinstance(response.json()["detail"], str)
    assert db.users.count_documents({}) == 0


def test_public_routes(client, google):
    assert client.get("/").status_code == 200
    assert client.get("/health").json() == client.get("/ready").json() == {"status": "ok"}
    assert google.calls == 0


def test_ready_reports_a_database_outage(client, monkeypatch):
    unreachable = AsyncMongoClient("mongodb://127.0.0.1:1")
    monkeypatch.setattr(client.app.state, "db", unreachable["x"])
    monkeypatch.setattr(blades.app, "READY_TIMEOUT", 0.1)
    response = client.get("/ready")
    assert (response.status_code, response.json()) == (503, {"status": "unavailable"})
    assert client.get("/health").status_code == 200
    client.portal.call(unreachable.close)


def test_public_keys_are_cached_and_made_up_key_ids_do_not_cause_fetches(client, google):
    for _ in range(3):
        assert client.put("/me", headers=auth(make_token())).status_code == 200
        assert client.get("/me", headers=auth(make_token(kid="made-up"))).status_code == 401
    assert google.calls == 1


def test_key_outage(client, google):
    google.down = True
    assert client.get("/me", headers=auth(make_token())).status_code == 503

    verifier = client.app.state.verifier
    google.down, verifier._tried_at = False, float("-inf")
    assert client.put("/me", headers=auth(make_token())).status_code == 200

    # Once fetched, keys keep working while Google is down.
    google.down, verifier._tried_at, verifier._fetched_at = True, float("-inf"), float("-inf")
    assert client.get("/me", headers=auth(make_token())).status_code == 200
    assert google.calls == 3


def test_emulator_mode_accepts_unsigned_tokens_for_its_own_project_only(settings):
    app = create_app(settings)
    app.state.verifier = TokenVerifier(PROJECT, emulator=True)
    now = int(time.time())
    with TestClient(app) as client:

        def status(key=None, algorithm="none", **claims):
            token = make_token(key=key, algorithm=algorithm, **claims)
            return client.put("/me", headers=auth(token)).status_code

        assert status() == 200
        assert status(aud="other-project") == 401
        assert status(iss="other") == 401
        assert status(exp=now - 60) == 401
        assert status(uid="") == 401
        assert status(key=KEY, algorithm="RS256") == 401


ENV = {
    "MONGO_URI": "mongodb://x",
    "DB_NAME": "x",
    "FIREBASE_PROJECT_ID": "x",
    "ALLOWED_ORIGINS": "https://a.example/, http://localhost:5173",
    "COACH_EMAILS": " Coach@Example.com ,,",
}


def test_settings():
    settings = Settings.from_env(ENV | {"RENDER": "true"})
    assert settings.allowed_origins == ("https://a.example", "http://localhost:5173")
    assert settings.coach_emails == {"coach@example.com"}
    assert settings.auth_emulator is False
    assert Settings.from_env(ENV | {"FIREBASE_AUTH_EMULATOR_HOST": "127.0.0.1:9099"}).auth_emulator is True


def test_refuses_to_start_with_emulator_on_render():
    with pytest.raises(RuntimeError, match="Render"):
        Settings.from_env(ENV | {"FIREBASE_AUTH_EMULATOR_HOST": "127.0.0.1:9099", "RENDER": "true"})


@pytest.mark.parametrize("name", ["MONGO_URI", "DB_NAME", "FIREBASE_PROJECT_ID", "ALLOWED_ORIGINS"])
def test_required_settings(name):
    with pytest.raises(RuntimeError, match=name):
        Settings.from_env(ENV | {name: " "})


CALENDAR = {
    "FRONTEND_URL": "https://a.example/",
    "GOOGLE_CLIENT_ID": "id",
    "GOOGLE_CLIENT_SECRET": "sssh",
    "TOKEN_ENCRYPTION_KEY": "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=",
}


def test_calendar_settings():
    settings = Settings.from_env(ENV | CALENDAR)
    assert settings.frontend_url == "https://a.example"
    assert not any(secret in repr(settings) for secret in ("sssh", CALENDAR["TOKEN_ENCRYPTION_KEY"]))
    # A bad key does not matter while no provider is configured
    Settings.from_env(ENV | {"TOKEN_ENCRYPTION_KEY": "bad"})


@pytest.mark.parametrize("prefix, provider", [("MICROSOFT", "outlook"), ("WHOOP", "whoop")])
def test_settings_of_other_providers(prefix, provider):
    other = {k.replace("GOOGLE", prefix): v for k, v in CALENDAR.items()}
    settings = Settings.from_env(ENV | other)
    assert set(configured_providers(settings)) == {provider}
    assert "sssh" not in repr(settings)
    assert set(configured_providers(Settings.from_env(ENV | CALENDAR | other))) == {"google", provider}
    for name in other:
        with pytest.raises(RuntimeError, match=name):
            Settings.from_env(ENV | other | {name: ""})


def test_starts_with_only_the_settings_from_before_whoop():
    assert set(configured_providers(Settings.from_env(ENV | CALENDAR))) == {"google"}
    assert configured_providers(Settings.from_env(ENV)) == {}


@pytest.mark.parametrize(
    "name, value",
    [*((name, "") for name in CALENDAR), ("TOKEN_ENCRYPTION_KEY", "too-short"), ("TOKEN_ENCRYPTION_KEY", "schlüssel")],
)
def test_incomplete_calendar_settings_refused(name, value):
    with pytest.raises(RuntimeError, match=name) as error:
        Settings.from_env(ENV | CALENDAR | {name: value})
    assert not value or value not in str(error.value)


def test_wildcard_origin_refused():
    with pytest.raises(RuntimeError, match="wildcard"):
        Settings.from_env(ENV | {"ALLOWED_ORIGINS": "*"})


@pytest.mark.parametrize("name", ["ALLOWED_ORIGINS", "FRONTEND_URL"])
@pytest.mark.parametrize(
    "bad",
    [
        "http://a.example",
        "a.example",
        "https://",
        "https://a.example/app",
        "https://a.example//",
        "https://a.example?x=1",
        "https://a.example#x",
        "https://me@a.example",
        "https://a.example:port",
        "https://a.example:443",
        "http://localhost:80",
        "http://localhost.evil.example",
        "ftp://localhost",
    ],
)
def test_bad_addresses_refused(name, bad):
    with pytest.raises(RuntimeError, match=f"^{name} must look like"):
        Settings.from_env(ENV | {name: bad})


def test_good_addresses():
    origins = "https://A.example/,http://localhost:5173,http://127.0.0.1:8080,https://b.example:8443"
    settings = Settings.from_env(ENV | {"ALLOWED_ORIGINS": origins, "FRONTEND_URL": "https://a.example"})
    assert settings.allowed_origins[0] == settings.frontend_url == "https://a.example"
    assert len(settings.allowed_origins) == 4


def test_frontend_url_must_be_an_allowed_origin():
    with pytest.raises(RuntimeError, match="FRONTEND_URL must be one of the ALLOWED_ORIGINS"):
        Settings.from_env(ENV | {"FRONTEND_URL": "https://other.example"})


def test_cors(client):
    def preflight(origin):
        headers = {
            "Origin": origin,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        }
        return client.options("/me", headers=headers)

    allowed = preflight("https://app.example")
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://app.example"
    assert "access-control-allow-origin" not in preflight("https://evil.example").headers
    # Errors need the header too, or the app cannot read them.
    unauthorized = client.get("/me", headers={"Origin": "https://app.example"})
    assert unauthorized.status_code == 401
    assert unauthorized.headers["access-control-allow-origin"] == "https://app.example"


def test_unexpected_errors_are_json_with_cors(client, caplog):
    @client.app.get("/crash")
    async def crash():
        raise ValueError("internal detail")

    client.put("/me", headers=auth(make_token("coach")))
    headers = auth(make_token("coach"))
    response = client.get("/crash", headers=headers | {"Origin": "https://app.example"})
    assert response.status_code == 500
    assert response.json() == {"detail": "Something went wrong on our side"}
    assert response.headers["access-control-allow-origin"] == "https://app.example"
    assert "internal detail" in caplog.text  # still in the server log
    evil = client.get("/crash", headers=headers | {"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in evil.headers
