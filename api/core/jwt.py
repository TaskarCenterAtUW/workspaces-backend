"""Verify TDEI access tokens against TDEI's published signing keys (JWKS).

The keys are fetched with an async HTTP client and cached here, so verifying a
token never blocks the event loop. PyJWT's PyJWKClient fetches with a blocking
urlopen (timeout 30 s) every 5 minutes and again for every token naming a key
it doesn't have; in this single-process server, every other request waits
while it does.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import jwt
from jwt import PyJWK, PyJWKSet
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError, PyJWKSetError

from api.core.config import settings
from api.core.logging import get_logger

logger = get_logger(__name__)

# Keys fetched less than this long ago are used as they are.
JWKS_TTL_SECONDS = 300
# Older keys are still used, up to this age, while one refresh runs in the
# background. Past it, verification waits for a fresh set and fails if TDEI
# can't be reached, as PyJWKClient did once its cache expired.
JWKS_MAX_AGE_SECONDS = 3600
# Minimum gap between fetch attempts that requests trigger without waiting for
# the TTL: a token naming a key we don't have (TDEI may have rotated keys), or
# a retry after a failed background refresh. Junk tokens can't make us hammer
# TDEI.
JWKS_RETRY_SECONDS = 30
JWKS_FETCH_TIMEOUT_SECONDS = 10


def jwks_url() -> str:
    base = settings.TDEI_OIDC_URL.rstrip("/")
    return f"{base}/realms/{settings.TDEI_OIDC_REALM}/protocol/openid-connect/certs"


# @test: Test that an unreachable or failing endpoint raises PyJWKClientConnectionError
# @test: Test that a response that isn't a JSON object raises PyJWKClientError
async def fetch_jwks(url: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=JWKS_FETCH_TIMEOUT_SECONDS) as client:
            response = await client.get(url)
            response.raise_for_status()
    except httpx.HTTPError as e:
        raise PyJWKClientConnectionError(
            f'Fail to fetch data from the url, err: "{e}"'
        ) from e
    try:
        data = response.json()
    except ValueError as e:
        raise PyJWKClientError("The JWKS endpoint did not return JSON") from e
    if not isinstance(data, dict):
        raise PyJWKClientError("The JWKS endpoint did not return a JSON object")
    return data


# @test: Test that only keys with a key ID and use "sig" (or no use) are kept
# @test: Test that a set with no signing keys raises PyJWKClientError
def signing_keys(data: dict[str, Any]) -> dict[str, PyJWK]:
    try:
        jwk_set = PyJWKSet.from_dict(data)
    except PyJWKSetError as e:
        raise PyJWKClientError(f"The JWKS endpoint returned no usable keys: {e}") from e
    keys = {
        key.key_id: key
        for key in jwk_set.keys
        if key.key_id and key.public_key_use in ("sig", None)
    }
    if not keys:
        raise PyJWKClientError("The JWKS endpoint did not contain any signing keys")
    return keys


class JWKSCache:
    """TDEI's signing keys by key ID, refreshed without blocking requests.

    At most one fetch runs at a time; every request that needs it awaits that
    same fetch.
    """

    def __init__(
        self,
        fetch: Callable[[], Awaitable[dict[str, Any]]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, PyJWK] = {}
        self._fetched_at: float | None = None  # last successful fetch
        self._attempted_at: float | None = None  # last fetch started
        self._refresh: asyncio.Task[None] | None = None

    # @test: Test that keys younger than JWKS_TTL_SECONDS are reused without a fetch
    # @test: Test that concurrent first requests share one fetch
    # @test: Test that stale keys are used while one background refresh runs
    # @test: Test that a failed background refresh is retried no sooner than JWKS_RETRY_SECONDS
    # @test: Test that keys older than JWKS_MAX_AGE_SECONDS aren't used when the refresh fails
    # @test: Test that an unknown key ID refetches at most once per JWKS_RETRY_SECONDS
    # @test: Test that a token without a key ID never triggers a fetch beyond the first
    async def get_signing_key(self, kid: str | None) -> PyJWK:
        now = self._clock()
        if self._fetched_at is None or now - self._fetched_at >= JWKS_MAX_AGE_SECONDS:
            await self._await_refresh()
        elif now - self._fetched_at >= JWKS_TTL_SECONDS and self._may_start_fetch(now):
            self._start_refresh()

        key = self._keys.get(kid) if kid else None
        if key is None and kid and (self._refreshing() or self._may_start_fetch(now)):
            await self._await_refresh()
            key = self._keys.get(kid)
        if key is None:
            raise PyJWKClientError(
                f'Unable to find a signing key that matches: "{kid}"'
            )
        return key

    def _refreshing(self) -> bool:
        return self._refresh is not None and not self._refresh.done()

    def _may_start_fetch(self, now: float) -> bool:
        if self._refreshing():
            return False
        return (
            self._attempted_at is None or now - self._attempted_at >= JWKS_RETRY_SECONDS
        )

    def _start_refresh(self) -> "asyncio.Task[None]":
        if self._refresh is None or self._refresh.done():
            self._attempted_at = self._clock()
            self._refresh = asyncio.create_task(self._run_refresh())
            self._refresh.add_done_callback(_log_refresh_failure)
        return self._refresh

    async def _await_refresh(self) -> None:
        # Shielded: a caller that gives up (client disconnect) doesn't cancel
        # the fetch other requests are waiting on.
        await asyncio.shield(self._start_refresh())

    async def _run_refresh(self) -> None:
        keys = signing_keys(await self._fetch())
        self._keys = keys
        self._fetched_at = self._clock()


def _log_refresh_failure(task: "asyncio.Task[None]") -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning(f"Refreshing TDEI signing keys failed: {task.exception()!r}")


_jwks_cache: JWKSCache | None = None


def _get_jwks_cache() -> JWKSCache:
    global _jwks_cache
    if _jwks_cache is None:
        url = jwks_url()
        _jwks_cache = JWKSCache(lambda: fetch_jwks(url))
    return _jwks_cache


# @test: Test that this class validates JSON payloads properly against the expected JWT/token format
# @test: Test that malformed JSON or JSON that doesn't validate doesn't succeed
# @test: Test that any failed network requests are handled gracefully and return a proper error (not just "Exception") or worse a false positive validation
# @test: Test that the event loop keeps serving other coroutines while the keys are fetched
async def validate_and_decode_token(token: str) -> dict:
    kid = jwt.get_unverified_header(token).get("kid")
    signing_key = await _get_jwks_cache().get_signing_key(kid)
    decoded = jwt.decode_complete(
        token,
        key=signing_key.key,
        algorithms=["RS256"],
        options={"verify_aud": False},
    )
    return decoded.get("payload", {})
