import json
import os
import re
import time
import uuid
from contextlib import contextmanager

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from pymongo import MongoClient

from blades.app import create_app
from blades.config import Settings
from blades.tokens import TokenVerifier

MONGO_URI = os.environ.get("TEST_MONGO_URI", "mongodb://127.0.0.1:27117")
PROJECT = "test-project"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_token(uid="alice", key=KEY, kid="key-1", algorithm="RS256", **claims):
    now = int(time.time())
    payload = {
        "sub": uid,
        "aud": PROJECT,
        "iss": f"https://securetoken.google.com/{PROJECT}",
        "iat": now - 60,
        "exp": now + 3600,
        "email": f"{uid}@example.com",
        "email_verified": True,
        "name": str(uid).title(),
    } | claims
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, key, algorithm, headers={"kid": kid})


SOME_ID = "0" * 24


def routes(app):
    for route in app.routes:
        for method in route.methods:
            yield method, route.path


def with_ids(path):
    provider = "whoop" if path.startswith("/fitness") else "google"
    return re.sub(r"{\w+}", SOME_ID, path.replace("{provider}", provider))


def auth(token):
    return {"Authorization": f"Bearer {token}"}


class FakeGoogle:
    """Stands in for Google's public key endpoint."""

    def __init__(self):
        self.calls = 0
        self.down = False

    def __call__(self, request):
        self.calls += 1
        if self.down:
            raise httpx.ConnectError("down")
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        return httpx.Response(200, json={"keys": [jwk | {"kid": "key-1", "alg": "RS256", "use": "sig"}]})


@contextmanager
def temporary_database():
    with MongoClient(MONGO_URI, serverSelectionTimeoutMS=3000) as client:
        name = f"blades_test_{uuid.uuid4().hex}"
        try:
            yield client[name]
        finally:
            client.drop_database(name)


@pytest.fixture(scope="session")
def worker_db():
    """One database per test process. Creating collections and indexes is the slow part, so they are kept."""
    with temporary_database() as database:
        yield database


@pytest.fixture
def db(worker_db):
    yield worker_db
    for name in worker_db.list_collection_names():
        worker_db[name].delete_many({})


@pytest.fixture
def new_db():
    with temporary_database() as database:
        yield database


@pytest.fixture
def settings(db):
    return Settings(
        mongo_uri=MONGO_URI,
        db_name=db.name,
        firebase_project_id=PROJECT,
        allowed_origins=("https://app.example",),
        coach_emails=frozenset({"coach@example.com"}),
    )


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def client(settings, google, db):
    app = create_app(settings)
    app.state.verifier = TokenVerifier(PROJECT, transport=httpx.MockTransport(google))
    with TestClient(app) as test_client:
        test_client.db = db
        yield test_client


class Person:
    """A signed-in user, already a club member unless member=False."""

    def __init__(self, client, uid, squad=None, member=True, **claims):
        self.client = client
        self.headers = auth(make_token(uid, **claims))
        self.profile = self("PUT", "/me").json()
        if member:
            client.db.users.update_one({"firebase_uid": uid}, {"$set": {"member": True}})
            self.profile = self("GET", "/me").json()
        if squad:
            self.profile = self("PATCH", "/me", json={"squad": squad}).json()
        self.id = self.profile["id"]

    def __call__(self, method, path, **kwargs):
        return self.client.request(method, path, headers=self.headers, **kwargs)

    def add_workout(self, **fields):
        workout = {"date": "2026-01-10", "sport": "Row", "type": "UT2", "duration": 60} | fields
        return self("POST", "/workouts", json=workout)

    def workouts(self, query=""):
        response = self("GET", f"/workouts{query}")
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def person(client):
    return lambda uid, squad=None, **options: Person(client, uid, squad, **options)
