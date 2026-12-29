"""Helpers for the calendar tests. No test talks to Google, Microsoft or WHOOP."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
from conftest import PROJECT
from cryptography.fernet import Fernet

from blades.app import create_app
from blades.tokens import TokenVerifier

KEY = Fernet.generate_key().decode()


def calendar_app(settings, sign_in_keys, clock=None, auto_sync=False, **handlers):
    """An app with these providers configured. `handlers` maps google/outlook/whoop to a fake HTTP handler."""
    configured = {"frontend_url": "https://app.example", "token_encryption_key": KEY}
    for name in handlers:
        prefix = {"outlook": "microsoft"}.get(name, name)
        configured |= {f"{prefix}_client_id": "client-id", f"{prefix}_client_secret": "client-secret"}
    app = create_app(replace(settings, **configured), auto_sync=auto_sync)
    app.state.verifier = TokenVerifier(PROJECT, transport=httpx.MockTransport(sign_in_keys))
    for name, handler in handlers.items():
        app.state.providers[name].transport = httpx.MockTransport(handler)
    if clock:
        app.state.clock = clock
    return app


class FakeClock:
    """Stands still until the test moves it."""

    def __init__(self):
        self.time = datetime.now(UTC).replace(microsecond=0)
        self.sleeping = 0

    def now(self):
        return self.time

    def advance(self, **delta):
        self.time += timedelta(**delta)

    async def sleep(self, seconds):
        until = self.time + timedelta(seconds=seconds)
        self.sleeping += 1
        try:
            while self.now() < until:
                await asyncio.sleep(0.002)
        finally:
            self.sleeping -= 1
