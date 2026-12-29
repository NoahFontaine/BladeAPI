"""Checks Firebase ID tokens. Needs only the project id, no service account."""

import asyncio
import logging
import time

import httpx
import jwt

log = logging.getLogger(__name__)

KEYS_URL = "https://www.googleapis.com/service_accounts/v1/jwk/securetoken@system.gserviceaccount.com"
KEYS_LIFETIME = 3600  # seconds
MIN_REFRESH_GAP = 10  # so tokens with made-up key ids cannot make us hammer Google
CLOCK_SKEW = 10


class KeysUnavailable(Exception):
    """Google's public keys could not be fetched, so no token can be checked."""


class TokenVerifier:
    def __init__(self, project_id: str, emulator: bool = False, transport: httpx.AsyncBaseTransport | None = None):
        self._project_id = project_id
        self._emulator = emulator
        self._transport = transport  # tests pass a fake one
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = self._tried_at = float("-inf")
        self._lock = asyncio.Lock()

    async def verify(self, token: str) -> dict:
        """Return the token's claims, or raise jwt.InvalidTokenError or KeysUnavailable."""
        header = jwt.get_unverified_header(token)
        if self._emulator:
            if header.get("alg") != "none":
                raise jwt.InvalidTokenError("Expected an Auth emulator token")
            key, algorithms = None, None
        else:
            key, algorithms = await self._key(header.get("kid")), ["RS256"]

        claims = jwt.decode(
            token,
            key,
            algorithms=algorithms,
            audience=self._project_id,
            issuer=f"https://securetoken.google.com/{self._project_id}",
            leeway=CLOCK_SKEW,
            options={
                "verify_signature": not self._emulator,
                # PyJWT turns these off with verify_signature unless they are explicit.
                "verify_exp": True,
                "verify_iat": True,
                "verify_nbf": True,
                "verify_aud": True,
                "verify_iss": True,
                "verify_sub": True,
                "require": ["exp", "iat", "aud", "iss", "sub"],
            },
        )
        if not claims["sub"]:
            raise jwt.InvalidTokenError("Empty sub")
        return claims

    async def _key(self, kid: str | None) -> jwt.PyJWK:
        if not kid:
            raise jwt.InvalidTokenError("Token has no key id")
        if kid not in self._keys or self._is_stale():
            async with self._lock:
                if kid not in self._keys or self._is_stale():
                    await self._refresh()
        if not self._keys:
            raise KeysUnavailable
        if kid not in self._keys:
            raise jwt.InvalidTokenError("Unknown key id")
        return self._keys[kid]

    def _is_stale(self) -> bool:
        return time.monotonic() - self._fetched_at > KEYS_LIFETIME

    async def _refresh(self) -> None:
        if time.monotonic() - self._tried_at < MIN_REFRESH_GAP:
            return
        self._tried_at = time.monotonic()
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=5) as client:
                response = await client.get(KEYS_URL)
                response.raise_for_status()
            self._keys = {k["kid"]: jwt.PyJWK(k, algorithm="RS256") for k in response.json()["keys"]}
            self._fetched_at = time.monotonic()
        except (httpx.HTTPError, ValueError, KeyError, jwt.PyJWTError) as error:
            # Keep the keys we have: Google publishes them well before and after use.
            log.warning("Could not fetch Firebase public keys: %s", type(error).__name__)
