"""Calendar providers. Each one is a small class with the methods of `Provider`."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Protocol
from urllib.parse import urlencode, urlsplit

import httpx

from .config import Settings
from .models import parse_instant

log = logging.getLogger(__name__)

TIMEOUT = 15  # seconds, per request

# Standard OAuth error codes. Nothing else from a provider's response is ever logged.
OAUTH_ERRORS = {
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
    "invalid_scope", "redirect_uri_mismatch", "access_denied", "interaction_required", "consent_required",
    "invalid_resource", "temporarily_unavailable",
}  # fmt: skip
MAX_RETRY_AFTER = timedelta(days=1)


class ProviderError(Exception):
    """The provider failed. The message is safe to show to the user."""

    def __init__(self, message: str, retry_after: timedelta | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class AccessRevoked(ProviderError):
    """The code or refresh token no longer works. Only connecting again helps."""

    def __init__(self, message: str = ""):  # without one, the kind of connection has its own (see kinds.py)
        super().__init__(message)


class ConsentRequired(AccessRevoked):
    """The person, or their organisation's administrator, has not allowed the access."""


@dataclass(frozen=True, repr=False)  # no repr, so tokens cannot end up in a log
class Tokens:
    access: str
    refresh: str | None
    scope: str = ""


Busy = list[tuple[datetime, datetime, bool]]  # start and end in UTC, all day. All-day dates are midnight UTC.


class Provider(Protocol):
    STATE_BYTES: int  # random bytes in the OAuth state
    transport: httpx.AsyncBaseTransport | None  # tests set a fake one

    def connect_url(self, state: str) -> str: ...
    async def exchange(self, code: str) -> Tokens: ...
    async def refresh(self, refresh_token: str) -> Tokens: ...
    async def busy(self, access_token: str, start: datetime, end: datetime) -> Busy: ...


def callback_url(settings: Settings, provider: str) -> str:
    return f"{settings.frontend_url}/calendar/callback/{provider}"


async def request(name: str, transport: httpx.AsyncBaseTransport | None, method: str, url: str, **kwargs) -> dict:
    """Return the JSON object. Raises ProviderError without details of the request or response body."""
    try:
        async with httpx.AsyncClient(transport=transport, timeout=TIMEOUT) as client:
            response = await client.request(method, url, **kwargs)
    except httpx.HTTPError as error:
        log.warning("%s: %s", name, type(error).__name__)
        raise ProviderError(f"{name} could not be reached") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if response.is_success and isinstance(body, dict):
        return body

    body = body if isinstance(body, dict) else {}
    code = body.get("error")
    code = code if isinstance(code, str) and code in OAUTH_ERRORS else "no known error code"
    log.warning("%s answered %s (%s)", name, response.status_code, code)
    if code == "consent_required" or not CONSENT_ERRORS.isdisjoint(as_list(body.get("error_codes"))):
        raise ConsentRequired(
            f"{name} access was not approved. If this is a school or work account, its IT administrator "
            "may have to approve Blades first. You can also connect a personal account"
        )
    if code in ("invalid_grant", "interaction_required"):
        raise AccessRevoked
    retry_after = parse_retry_after(response.headers.get("Retry-After"))
    if response.status_code == 429 or retry_after:
        raise ProviderError(f"{name} is too busy, try again later", retry_after)
    raise ProviderError(f"{name} answered with an error ({response.status_code})")


# Microsoft: consent missing, administrator approval required (two forms). These only pick a
# clearer message, because Microsoft may change the numbers.
CONSENT_ERRORS = {65001, 90094, 90095}


def as_list(value) -> list[int]:
    return [item for item in value if isinstance(item, int)] if isinstance(value, list) else []


def parse_retry_after(value: str | None) -> timedelta | None:
    """The header is a number of seconds or a date."""
    if not value:
        return None
    try:
        if value.strip().isdecimal():
            wait = timedelta(seconds=min(int(value), MAX_RETRY_AFTER.total_seconds()))
        else:
            wait = parsedate_to_datetime(value) - datetime.now(UTC)
    except (ValueError, TypeError, OverflowError):
        return None
    return min(wait, MAX_RETRY_AFTER) if wait > timedelta(0) else None


class Google:
    AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    FREEBUSY_URL = "https://www.googleapis.com/calendar/v3/freeBusy"
    SCOPE = "https://www.googleapis.com/auth/calendar.freebusy"
    NAME = "Google Calendar"
    STATE_BYTES = 32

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
        body = await request(self.NAME, self.transport, "POST", self.TOKEN_URL, data=self._client | form)
        if not body.get("access_token"):
            raise ProviderError("Google Calendar sent an unexpected answer")
        return Tokens(body["access_token"], body.get("refresh_token"), body.get("scope") or "")

    async def busy(self, access_token: str, start: datetime, end: datetime) -> Busy:
        query = {"timeMin": start.isoformat(), "timeMax": end.isoformat(), "items": [{"id": "primary"}]}
        headers = {"Authorization": f"Bearer {access_token}"}
        body = await request(self.NAME, self.transport, "POST", self.FREEBUSY_URL, json=query, headers=headers)
        # A calendar that failed is reported inside a 200, and looks empty.
        try:
            calendar = body["calendars"]["primary"]
            if calendar.get("errors"):
                raise ProviderError("Google Calendar could not read this calendar")
            blocks = [tuple(parse_instant(b[k]).astimezone(UTC) for k in ("start", "end")) for b in calendar["busy"]]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ProviderError("Google Calendar sent an unexpected answer") from None
        return [(start, end, False) for start, end in blocks if end > start]


class Outlook:
    # "common" accepts work, school and personal accounts
    AUTH_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    TOKEN_URL = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
    GRAPH_HOST = "graph.microsoft.com"
    VIEW_URL = f"https://{GRAPH_HOST}/v1.0/me/calendar/calendarView"
    # The least that calendarView accepts, for every account type. offline_access gives a refresh token.
    SCOPE = f"offline_access https://{GRAPH_HOST}/Calendars.ReadBasic"
    NAME = "Outlook"
    STATE_BYTES = 32
    PAGE_SIZE, MAX_PAGES = 250, 40
    NOT_BUSY = {"free", "workingElsewhere"}

    def __init__(self, settings: Settings):
        self.transport = None
        self._client = {"client_id": settings.microsoft_client_id, "client_secret": settings.microsoft_client_secret}
        self._redirect_uri = callback_url(settings, "outlook")

    def connect_url(self, state: str) -> str:
        params = {
            "client_id": self._client["client_id"],
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "response_mode": "query",
            "scope": self.SCOPE,
            "prompt": "select_account",  # people often have a school and a personal account
            "state": state,
        }
        return f"{self.AUTH_URL}?{urlencode(params)}"

    async def exchange(self, code: str) -> Tokens:
        tokens = await self._tokens(grant_type="authorization_code", code=code, redirect_uri=self._redirect_uri)
        # Without a scope in the answer, everything we asked for was granted.
        if tokens.scope and "calendars.read" not in tokens.scope.lower():
            raise ProviderError("Microsoft did not give permission to read this calendar. Connect again and allow it")
        if not tokens.refresh:
            raise ProviderError("Microsoft did not give lasting access. Connect again and allow it")
        return tokens

    async def refresh(self, refresh_token: str) -> Tokens:
        return await self._tokens(grant_type="refresh_token", refresh_token=refresh_token)

    async def _tokens(self, **form) -> Tokens:
        form |= self._client | {"scope": self.SCOPE}
        body = await request(self.NAME, self.transport, "POST", self.TOKEN_URL, data=form)
        if not body.get("access_token"):
            raise ProviderError("Outlook sent an unexpected answer")
        return Tokens(body["access_token"], body.get("refresh_token"), body.get("scope") or "")

    async def busy(self, access_token: str, start: datetime, end: datetime) -> Busy:
        query = {
            "startDateTime": start.isoformat(),
            "endDateTime": end.isoformat(),
            "$select": "start,end,isAllDay,isCancelled,showAs",  # no subjects
            "$top": self.PAGE_SIZE,
        }
        headers = {"Authorization": f"Bearer {access_token}", "Prefer": 'outlook.timezone="UTC"'}
        url, blocks = f"{self.VIEW_URL}?{urlencode(query)}", []
        for _ in range(self.MAX_PAGES):
            page = await request(self.NAME, self.transport, "GET", url, headers=headers)
            try:
                blocks += [self._block(e) for e in page["value"] if self._is_busy(e)]
                url = page.get("@odata.nextLink")
                if not url:
                    return [block for block in blocks if block[1] > block[0]]
                self._check_link(url)
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                raise ProviderError("Outlook sent an unexpected answer") from None
        # Part of a calendar would look like free time, so this is a failure.
        raise ProviderError("This Outlook calendar has too many events")

    def _check_link(self, url: str) -> None:
        """The access token goes along, so it must be Microsoft Graph itself."""
        link = urlsplit(url)
        if link.scheme != "https" or link.netloc.lower() != self.GRAPH_HOST:
            raise ValueError

    def _is_busy(self, event: dict) -> bool:
        return not event.get("isCancelled") and event.get("showAs") not in self.NOT_BUSY

    def _block(self, event: dict) -> tuple[datetime, datetime, bool]:
        start, end = (self._utc(event[k]) for k in ("start", "end"))
        if event.get("isAllDay"):
            # These are midnights. If they come converted from the calendar's own zone, the nearest one is meant.
            start, end = (
                (t + timedelta(hours=12)).replace(hour=0, minute=0, second=0, microsecond=0) for t in (start, end)
            )
            return start, end, True
        return start, end, False

    @staticmethod
    def _utc(value: dict) -> datetime:
        """Graph sends {"dateTime": "2026-01-31T09:00:00.0000000", "timeZone": "UTC"}; UTC is what we asked for."""
        time = datetime.fromisoformat(value["dateTime"])
        if value["timeZone"] != "UTC" or time.tzinfo is not None:
            raise ValueError
        return time.replace(tzinfo=UTC, microsecond=time.microsecond // 1000 * 1000)


def configured_providers(settings: Settings) -> dict[str, Provider]:
    providers = {}
    if settings.google_client_id:
        providers["google"] = Google(settings)
    if settings.microsoft_client_id:
        providers["outlook"] = Outlook(settings)
    return providers
