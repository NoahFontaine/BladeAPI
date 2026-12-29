"""Calendar providers. Each one is a small class with the methods of `Provider`."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urlencode

import httpx

from .config import Settings
from .models import parse_instant

log = logging.getLogger(__name__)

TIMEOUT = 15  # seconds, per request

# Standard OAuth error codes. Nothing else from a provider's response is ever logged.
OAUTH_ERRORS = {
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
    "invalid_scope", "redirect_uri_mismatch", "access_denied",
}  # fmt: skip


class ProviderError(Exception):
    """The provider failed. The message is safe to show to the user."""


class AccessRevoked(ProviderError):
    """invalid_grant: the code or refresh token no longer works."""


@dataclass(frozen=True, repr=False)  # no repr, so tokens cannot end up in a log
class Tokens:
    access: str
    refresh: str | None
    scope: str = ""


Busy = list[tuple[datetime, datetime]]


class Provider(Protocol):
    transport: httpx.AsyncBaseTransport | None  # tests set a fake one

    def connect_url(self, state: str) -> str: ...
    async def exchange(self, code: str) -> Tokens: ...
    async def refresh(self, refresh_token: str) -> Tokens: ...
    async def busy(self, access_token: str, start: datetime, end: datetime) -> Busy: ...


def callback_url(settings: Settings, provider: str) -> str:
    return f"{settings.frontend_url}/calendar/callback/{provider}"


async def post(name: str, transport: httpx.AsyncBaseTransport | None, url: str, **kwargs) -> dict:
    """POST and return the JSON object. Raises ProviderError without details of the request or response body."""
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            response = await client.post(url, **kwargs)
    except httpx.HTTPError as error:
        log.warning("%s: %s", name, type(error).__name__)
        raise ProviderError(f"{name} could not be reached") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(body, dict):
        return body

    code = body.get("error") if isinstance(body, dict) else None
    code = code if isinstance(code, str) and code in OAUTH_ERRORS else "no known error code"
    log.warning("%s answered %s (%s)", name, response.status_code, code)
    if code == "invalid_grant":
        raise AccessRevoked(f"{name} no longer accepts this connection")
    raise ProviderError(f"{name} answered with an error ({response.status_code})")


class Google:
    AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
    SCOPE = "https://www.googleapis.com/auth/calendar.freebusy"
    NAME = "Google Calendar"

    def __init__(self, settings: Settings):
        self.transport = None
        self._client = {"client_id": settings.google_client_id, "client_secret": settings.google_client_secret}
        self._redirect_uri = callback_url(settings, "google")

    def connect_url(self, state: str) -> str:
        params = {
            "client_id": self._client["client_id"],
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": self.SCOPE,
            "access_type": "offline",
            "prompt": "consent",  # otherwise a second connect returns no refresh token
            "state": state,
        }
        return f"{self.AUTH_URL}?{urlencode(params)}"

    async def exchange(self, code: str) -> Tokens:
        tokens = await self._tokens(grant_type="authorization_code", code=code, redirect_uri=self._redirect_uri)
        if self.SCOPE not in tokens.scope.split():
            raise ProviderError("Google did not give permission to see busy times. Connect again and allow it")
        if not tokens.refresh:
            raise ProviderError(
                "Google did not give lasting access. Remove Blades at myaccount.google.com/connections, then connect again"
            )
        return tokens

    async def refresh(self, refresh_token: str) -> Tokens:
        return await self._tokens(grant_type="refresh_token", refresh_token=refresh_token)

    async def _tokens(self, **form) -> Tokens:
        body = await post(self.NAME, self.transport, self.TOKEN_URL, data=self._client | form)
        if not body.get("access_token"):
            raise ProviderError("Google Calendar sent an unexpected answer")
        return Tokens(body["access_token"], body.get("refresh_token"), body.get("scope") or "")

    async def busy(self, access_token: str, start: datetime, end: datetime) -> Busy:
        query = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": "primary"}]}
        headers = {"Authorization": f"Bearer {access_token}"}
        body = await post(self.NAME, self.transport, self.FREEBUSY_URL, json=query, headers=headers)
        # A calendar that failed is reported inside a 200, and looks empty.
        try:
            calendar = body["calendars"]["primary"]
            if calendar.get("errors"):
                raise ProviderError("Google Calendar could not read this calendar")
            blocks = [tuple(parse_instant(b[k]).astimezone(UTC) for k in ("start", "end")) for b in calendar["busy"]]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ProviderError("Google Calendar sent an unexpected answer") from None
        return [(start, end) for start, end in blocks if end > start]


def configured_providers(settings: Settings) -> dict[str, Provider]:
    return {"google": Google(settings)} if settings.google_client_id else {}
