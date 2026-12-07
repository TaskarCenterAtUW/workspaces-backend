import asyncio
import base64
import hashlib
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import StrEnum
from typing import NamedTuple
from urllib.parse import quote
from uuid import UUID

import cachetools
import httpx
import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.security.utils import get_authorization_scheme_param
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from api.core.config import settings
from api.core.database import get_osm_session, get_task_session, osm_engine, task_engine
from api.core.jwt import validate_and_decode_token
from api.core.logging import get_logger
from api.src.users.schemas import WorkspaceUserRoleType
from api.src.workspaces.schemas import WorkspaceType

# Test outline:
# @test: Test that the permissions structure here matches what is described in CLAUDE.md
# @test: Test that the methods on the UserInfo class return the correct values for a given set of project groups and workspace roles
# @test: Test that any failed network requests are handled gracefully
# @test: Test that the caching mechanism works correctly and evicts entries when roles change
# @test: Test that with WS_USER_INFO_SERVE_STALE_SECONDS=0, a request after the user-info cache TTL waits for fresh TDEI project-group roles and workspace access
# @test: Test that after the TTL but within WS_USER_INFO_SERVE_STALE_SECONDS, a proxied OSM request gets the cached entry at once, marked stale on request.state, and it is refreshed in the background (one refresh per burst), the refreshed roles applying from the next request; past that window the request waits for a fetch
# @test: Test that an /api/v1/ request after the TTL always waits for fresh permissions, so a user just added to a project group sees it on that request
# @test: Test that fetch_fresh_user_info returns freshly fetched permissions, joining a fetch already running for the user and token
# @test: Test that a failed background refresh drops the stale entry, so the next request fetches in the foreground and gets the refusal itself
# @test: Test that concurrent requests missing the cache for the same user and token share one TDEI fetch (and OSM token upsert), including its failure; and that a fetch finding an entry for the same token fetched within the TTL uses it
# @test: Test that if the request running a shared fetch is cancelled, a request waiting on it runs the fetch itself rather than failing; and that cancelling a waiter leaves the fetch running
# @test: Test that evict_user_from_cache during a fetch keeps that fetch's result out of the cache
# @test: Test that close_tdei_client cancels background refreshes before closing the clients
# @test: Test that the TDEI clients keep idle connections for WS_HTTP_KEEPALIVE_SECONDS
# @test: Test that when WS_OSM_TOKEN_BRIDGE_ENABLED, a validated token is mirrored into oauth_access_tokens with the doorkeeper application + system-owner user + caller user auto-provisioned and expires_in from the JWT exp; and is a no-op when disabled
# @test: Test that re-presenting a token reactivates its OSM row (revoked_at cleared, expiry refreshed) and that a rotated (superseded) token is revoked, both gated on WS_OSM_TOKEN_BRIDGE_ENABLED
# @test: Test that a fresh cache hit is logged at DEBUG only (nearly every request is one), and a stale hit that starts a background refresh at INFO
# @test: Test that every 401 from validate_token logs why the token was refused and its exp/jti, never the token itself, and at most once a minute per token

# Set up logger for this module
logger = get_logger(__name__)

# Tokens are refused silently otherwise, and a client that retries on 401 can
# send the same bad token dozens of times a second (179,102 times in 44 minutes
# for one browser tab on 2026-09-26), so each distinct token is logged at most
# once per window, with a count of the repeats it stood for.
_REJECTION_LOG_WINDOW_S = 60
_rejection_log: dict[str, tuple[float, int]] = {}

# Values a client sends when it has lost its token rather than holding a bad
# one. Not secrets, and the most useful thing the log can show.
_NON_TOKEN_VALUES = {"", "null", "undefined", "none", "false", "[object object]"}


def _describe_token(token: str) -> str:
    """Summarise a token for a log line without revealing it."""
    if token.strip().lower() in _NON_TOKEN_VALUES:
        return f"value {token!r}"
    if token.count(".") != 2:
        return f"not a JWT ({len(token)} chars)"
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except Exception:
        return f"undecodable JWT ({len(token)} chars)"

    def when(key: str) -> str:
        value = claims.get(key)
        if not isinstance(value, (int, float)):
            return "-"
        return datetime.fromtimestamp(value, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )

    return (
        f"exp={when('exp')} iat={when('iat')} iss={claims.get('iss', '-')} "
        f"azp={claims.get('azp', '-')} typ={claims.get('typ', '-')} "
        f"sub={claims.get('sub', '-')} jti={claims.get('jti', '-')}"
    )


def _log_rejected_token(token: str, reason: str) -> None:
    """Log why a bearer token got a 401, rate-limited per token."""
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.monotonic()
    # A token never logged before is logged now, whatever the clock reads:
    # monotonic() counts from boot, so defaulting "last logged" to 0 silenced
    # every refusal in a process's first minute on a freshly started host.
    entry = _rejection_log.get(key)
    suppressed = entry[1] if entry else 0

    if entry and now - entry[0] < _REJECTION_LOG_WINDOW_S:
        _rejection_log[key] = (entry[0], suppressed + 1)
        return

    if len(_rejection_log) > 1000:  # a bound, not a cache: forget old tokens
        _rejection_log.clear()
    _rejection_log[key] = (now, 0)

    repeats = (
        f" (refused {suppressed} more times since last logged)" if suppressed else ""
    )
    logger.warning(
        f"Rejected bearer token: {reason}; {_describe_token(token)}{repeats}"
    )


def _now() -> float:
    """The cache's clock. Its own name so tests can move it without moving
    asyncio's, which also reads time.monotonic()."""
    return time.monotonic()


class _CachedUser(NamedTuple):
    info: "UserInfo"
    fetched_at: float  # _now() when the fetch that produced `info` started


# Keyed by a user's OIDC subject. An entry is fresh for
# WS_USER_INFO_CACHE_TTL_SECONDS, then servable while it is refreshed in the
# background until WS_USER_INFO_SERVE_STALE_SECONDS, after which the cache drops
# it. Evict entries when roles change. We still validate the JWT signature and
# expiry on every request before reading a cached record.
_user_info_cache: cachetools.TTLCache[UUID, _CachedUser] = cachetools.TTLCache(
    maxsize=1000,
    ttl=max(
        settings.WS_USER_INFO_CACHE_TTL_SECONDS,
        settings.WS_USER_INFO_SERVE_STALE_SECONDS,
    ),
    timer=lambda: _now(),
)  # type: ignore[assignment]  # cachetools ctor can't infer key/value types

# Fetches of a user's permissions in progress, keyed by (user, token jti).
# Requests that miss the cache together share one fetch instead of each calling
# TDEI and upserting the OSM token: the editor loads a map view as ~30-36
# parallel tile requests, and over HTTP/2 they all arrive at once (measured on
# stage 2026-12-04: 32-36 simultaneous TDEI calls per cold pan).
_inflight_fetches: dict[tuple[UUID, str], "asyncio.Future[UserInfo]"] = {}

# Background refreshes of stale entries: the keys being refreshed (so a burst
# starts one), and the tasks (so they aren't garbage-collected mid-run).
_refreshing: set[tuple[UUID, str]] = set()
_refresh_tasks: set["asyncio.Task[None]"] = set()

# Shared HTTP client for TDEI backend calls. Initialized by main.py lifespan.
_tdei_client: httpx.AsyncClient | None = None
_tdei_api_client: httpx.AsyncClient | None = None


def http_limits(max_keepalive_connections: int = 20) -> httpx.Limits:
    """Connection-pool limits for clients that call our upstreams.

    Only the keep-alive expiry differs from httpx's default; see
    WS_HTTP_KEEPALIVE_SECONDS.
    """
    return httpx.Limits(
        max_connections=100,
        max_keepalive_connections=max_keepalive_connections,
        keepalive_expiry=settings.WS_HTTP_KEEPALIVE_SECONDS,
    )


def init_tdei_client() -> None:
    global _tdei_client, _tdei_api_client
    _tdei_client = httpx.AsyncClient(
        base_url=settings.TDEI_BACKEND_URL,
        timeout=httpx.Timeout(connect=10, read=30, write=30, pool=10),
        limits=http_limits(),
    )
    _tdei_api_client = httpx.AsyncClient(
        base_url=settings.TDEI_API_BACKEND_URL,
        timeout=httpx.Timeout(connect=10, read=30, write=30, pool=10),
        limits=http_limits(),
    )


async def close_tdei_client() -> None:
    global _tdei_client, _tdei_api_client
    # Background refreshes use these clients; stop them first.
    for task in list(_refresh_tasks):
        task.cancel()
    if _refresh_tasks:
        await asyncio.gather(*_refresh_tasks, return_exceptions=True)
    if _tdei_client is not None:
        await _tdei_client.aclose()
        _tdei_client = None
    if _tdei_api_client is not None:
        await _tdei_api_client.aclose()
        _tdei_api_client = None


class TdeiProjectGroupUser:
    """One member of a TDEI project group, as returned by
    ``GET /project-group/{pg_id}/users``.

    Field names are normalised here because the upstream JSON shape varies
    across deployments (`user_id` vs `id`, `username` vs `display_name`).
    """

    def __init__(
        self,
        *,
        auth_uid: str,
        email: str | None,
        display_name: str | None,
    ) -> None:
        self.auth_uid = auth_uid
        self.email = email
        self.display_name = display_name


# @test: Members are named from first_name and last_name, not username (their email); a member with neither has no name
async def fetch_project_group_users(
    project_group_id: str,
    bearer_token: str,
) -> list[TdeiProjectGroupUser]:
    """Page through ``GET /project-group/{pg_id}/users`` on TDEI.

    Returns every member of the project group. The endpoint is paginated
    server-side; we fetch all pages so the caller can look up an
    arbitrary user UUID without guessing page numbers. Raises 502 if
    TDEI is unreachable, 401 if the token is rejected.
    """
    if _tdei_client is None:  # pragma: no cover — lifespan should init this
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI client is not initialised",
        )

    headers = {"Authorization": f"Bearer {bearer_token}"}
    page_no = 1
    page_size = 200
    out: list[TdeiProjectGroupUser] = []
    while True:
        try:
            response = await _tdei_client.get(
                f"project-group/{project_group_id}/users",
                headers=headers,
                params={"page_no": page_no, "page_size": page_size},
            )
        except httpx.RequestError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not reach TDEI backend to fetch project group users",
            ) from None

        if response.status_code == 401:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="TDEI rejected the bearer token",
            )
        if response.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"TDEI returned {response.status_code} when listing "
                    f"users for project group {project_group_id}"
                ),
            )

        try:
            page = response.json()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="TDEI returned a non-JSON body",
            ) from None

        if not isinstance(page, list) or not page:
            break

        for row in page:
            uid = row.get("user_id")
            if not uid:
                continue
            # The person's name, not `username`: in TDEI that is their email,
            # and this becomes their public OSM display name.
            full_name = " ".join(
                part
                for part in (
                    str(row.get("first_name") or "").strip(),
                    str(row.get("last_name") or "").strip(),
                )
                if part
            )
            out.append(
                TdeiProjectGroupUser(
                    auth_uid=str(uid),
                    email=row.get("email"),
                    display_name=full_name or None,
                )
            )

        if len(page) < page_size:
            break
        page_no += 1

    return out


def same_uuid(a: object, b: object) -> bool:
    """True when both values parse to the same UUID.

    TDEI ids are UUIDs, but nothing guarantees the canonical lowercase,
    hyphenated form we get from ``str(UUID)``. Comparing parsed values avoids
    a missed match on case or hyphens. Values that don't parse as UUIDs fall
    back to exact string comparison.
    """
    try:
        return UUID(str(a)) == UUID(str(b))
    except ValueError:
        return str(a) == str(b)


class TdeiDataset:
    """The fields of a TDEI dataset that workspace creation checks, as
    returned by ``GET /datasets?tdei_dataset_id=...``.
    """

    # TDEI marks a released dataset "Publish"; unreleased ones are "Pre-Release".
    RELEASED_STATUS = "Publish"

    def __init__(
        self,
        *,
        tdei_dataset_id: str,
        project_group_id: str,
        status: str,
        data_type: str,
    ) -> None:
        self.tdei_dataset_id = tdei_dataset_id
        self.project_group_id = project_group_id
        self.status = status
        # "osw", "flex" or "pathways" -- the WorkspaceType values
        self.data_type = data_type

    @property
    def is_released(self) -> bool:
        return self.status == self.RELEASED_STATUS

    def matches_type(self, workspace_type: WorkspaceType) -> bool:
        return self.data_type.strip().lower() == workspace_type.value


# @test: Test that fetch_tdei_dataset returns the dataset's project group, status and data type, None when TDEI returns no match, and 502 when TDEI is unreachable, rejects the token, answers non-200, or returns a non-JSON or non-list body
# @test: Test that fetch_tdei_dataset matches the dataset id regardless of case or hyphens
async def fetch_tdei_dataset(
    dataset_id: str,
    bearer_token: str,
) -> TdeiDataset | None:
    """Look up one dataset via ``GET /datasets?tdei_dataset_id=...`` on TDEI.

    Returns None when TDEI has no dataset with that id visible to the caller.
    Raises 502 if TDEI is unreachable or answers with anything but a JSON
    list -- including a 401: validate_token has already accepted the caller's
    token, so a rejection here is a TDEI-side mismatch (e.g. a wrong
    TDEI_API_BACKEND_URL), not an expired session the client should act on.
    """
    if _tdei_api_client is None:  # pragma: no cover — lifespan should init this
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI API client is not initialised",
        )

    try:
        response = await _tdei_api_client.get(
            "datasets",
            headers={"Authorization": f"Bearer {bearer_token}"},
            # status=All includes unreleased datasets, which TDEI omits by default
            params={"tdei_dataset_id": dataset_id, "status": "All"},
        )
    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach TDEI backend to fetch dataset details",
        ) from None

    if response.status_code == 401:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI rejected the bearer token when fetching dataset details",
        )
    if response.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"TDEI returned {response.status_code} when fetching "
                f"dataset {dataset_id}"
            ),
        )

    try:
        rows = response.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI returned a non-JSON body",
        ) from None

    if not isinstance(rows, list):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI returned an unexpected response shape for datasets",
        )

    for row in rows:
        if not isinstance(row, dict) or not same_uuid(
            row.get("tdei_dataset_id"), dataset_id
        ):
            continue
        return TdeiDataset(
            tdei_dataset_id=dataset_id,
            project_group_id=str(
                (row.get("project_group") or {}).get("tdei_project_group_id", "")
            ),
            status=str(row.get("status", "")),
            data_type=str(row.get("data_type", "")),
        )
    return None


def _parse_tdei_datetime(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp from TDEI; None when missing or unparseable.

    A value without an offset (``2026-12-31T23:59:59`` or ``2026-12-31``) is
    taken as UTC, so the result can always be compared with an aware datetime.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class TdeiReferralCode:
    """A TDEI referral code (a "campaign") as returned by
    ``GET /referral-codes/{code}``.

    That endpoint answers only for a code that is currently usable, and its
    body has no project group or id: which project group a code belongs to can
    only be read from the project group's own list of codes.
    """

    def __init__(
        self,
        *,
        code: str,
        name: str,
        valid_from: datetime | None,
        valid_to: datetime | None,
    ) -> None:
        self.code = code
        self.name = name
        self.valid_from = valid_from
        self.valid_to = valid_to


# @test: Test that fetch_tdei_referral_code returns the code's name and validity, None when TDEI answers 410, and 502 when TDEI is unreachable, answers another status, or returns a non-JSON or non-object body
# @test: Test that fetch_tdei_referral_code URL-encodes the code in the path
async def fetch_tdei_referral_code(code: str) -> TdeiReferralCode | None:
    """Look up a referral code via ``GET /referral-codes/{code}`` on TDEI.

    The endpoint is public, so no token is sent. Returns None when TDEI answers
    410, which it does for a code that doesn't exist *and* for one that is
    expired or inactive -- TDEI doesn't tell them apart. Raises 502 if TDEI is
    unreachable or answers with anything else unusable.
    """
    if _tdei_client is None:  # pragma: no cover — lifespan should init this
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI client is not initialised",
        )

    try:
        response = await _tdei_client.get(f"referral-codes/{quote(code, safe='')}")
    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach TDEI backend to look up the referral code",
        ) from None

    if response.status_code == 410:
        return None
    if response.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"TDEI returned {response.status_code} for the referral code",
        )

    try:
        body = response.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI returned a non-JSON body",
        ) from None

    if not isinstance(body, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI returned an unexpected response shape for a referral code",
        )

    return TdeiReferralCode(
        code=str(body.get("code") or code),
        name=str(body.get("name") or ""),
        valid_from=_parse_tdei_datetime(body.get("valid_from")),
        valid_to=_parse_tdei_datetime(body.get("valid_to")),
    )


class TdeiProjectGroupReferralCode:
    """A referral code as a project group's own list returns it
    (``GET /project-group/{id}/referral-codes``): unlike the public lookup, it
    carries the code's id and whether it is active."""

    def __init__(
        self,
        *,
        id: str,
        code: str,
        name: str,
        is_active: bool,
        valid_to: datetime | None,
    ) -> None:
        self.id = id
        self.code = code
        self.name = name
        self.is_active = is_active
        self.valid_to = valid_to

    @property
    def is_usable(self) -> bool:
        """Active and not past its end date (if it has one)."""
        return self.is_active and (
            self.valid_to is None or self.valid_to >= datetime.now(timezone.utc)
        )


# @test: Test that fetch_tdei_pg_referral_code reads further pages until it finds the exact code, and stops at an empty page
# @test: Test that fetch_tdei_pg_referral_code returns the project group's code matching case-insensitively, None when the group has no such code, and 502 when TDEI is unreachable, refuses the caller, answers another status, or returns an unusable body
async def fetch_tdei_pg_referral_code(
    project_group_id: str, code: str, bearer_token: str
) -> TdeiProjectGroupReferralCode | None:
    """Find ``code`` in a project group's referral codes on TDEI.

    This is the only TDEI call that says which project group a code belongs
    to. TDEI lets only that group's POCs (and TDEI admins) make it, so call
    it with a POC's token. Its ``code`` filter is a partial match (``TEAM1``
    also finds ``TEAM10``), so pages are read until the exact code turns up or
    an empty page ends the list; the match is case-insensitive, as TDEI itself
    compares codes. Returns None when the group has no such code. Raises 502
    for any failure, a 401/403 included: the caller has already been checked
    to be a POC.
    """
    if _tdei_client is None:  # pragma: no cover — lifespan should init this
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI client is not initialised",
        )

    page_size = 50
    page_no = 1
    while True:
        try:
            response = await _tdei_client.get(
                f"project-group/{quote(project_group_id, safe='')}/referral-codes",
                headers={"Authorization": f"Bearer {bearer_token}"},
                params={"code": code, "page_no": page_no, "page_size": page_size},
            )
        except httpx.RequestError:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Could not reach TDEI backend to look up the campaign",
            ) from None

        if response.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"TDEI returned {response.status_code} listing the project "
                    "group's campaigns"
                ),
            )

        try:
            body = response.json()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="TDEI returned a non-JSON body",
            ) from None

        rows = body.get("data") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="TDEI returned an unexpected response shape for campaigns",
            )

        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("code") or "").upper() != code.upper():
                continue
            return TdeiProjectGroupReferralCode(
                id=str(row.get("id") or ""),
                code=str(row.get("code")),
                name=str(row.get("name") or ""),
                is_active=row.get("is_active") is True,
                valid_to=_parse_tdei_datetime(row.get("valid_to")),
            )

        # Stop on an empty page, not a short one: TDEI may cap page_size
        # below what we ask for, and then every page would look short.
        if not rows:
            return None
        page_no += 1


# @test: Test that apply_tdei_referral_code posts with the user's token and returns on a true 200, raises 403 when TDEI answers 410, and 502 when TDEI is unreachable, rejects the token, answers another status, or answers anything but true
async def apply_tdei_referral_code(code: str, bearer_token: str) -> None:
    """Add the token's user to the code's project group via
    ``POST /referral-codes/apply/{code}`` on TDEI.

    Raises 403 when TDEI answers 410 (the code is expired, inactive or
    unknown). Raises 502 for anything else unusable -- including a 401:
    validate_token has already accepted the token, so a rejection here is a
    TDEI-side mismatch, not an expired session the client should act on.
    """
    if _tdei_client is None:  # pragma: no cover — lifespan should init this
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI client is not initialised",
        )

    try:
        response = await _tdei_client.post(
            f"referral-codes/apply/{quote(code, safe='')}",
            headers={"Authorization": f"Bearer {bearer_token}"},
        )
    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach TDEI backend to apply the referral code",
        ) from None

    if response.status_code == 410:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This invite has expired. Ask your lead for a new QR code.",
        )
    if response.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"TDEI returned {response.status_code} applying the referral code",
        )

    try:
        applied = response.json()
    except Exception:
        applied = None
    if applied is not True:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="TDEI did not confirm applying the referral code",
        )


# @test: Test that fetch_tdei_project_group_name returns the matching group's name, and None (without raising) when TDEI is unreachable, answers non-200, or has no matching group
async def fetch_tdei_project_group_name(
    project_group_id: str, bearer_token: str
) -> str | None:
    """Name of a project group via ``GET /project-group?tdei_project_group_id=``.

    Only used for display, so any failure returns None rather than an error:
    a screen without the group's name is better than no screen.
    """
    if _tdei_client is None:  # pragma: no cover — lifespan should init this
        return None

    try:
        response = await _tdei_client.get(
            "project-group",
            headers={"Authorization": f"Bearer {bearer_token}"},
            params={"tdei_project_group_id": project_group_id},
        )
        rows = response.json() if response.status_code == 200 else None
    except Exception as e:
        logger.warning(f"Could not fetch TDEI project group name: {e}")
        return None

    if not isinstance(rows, list):
        logger.warning(
            f"TDEI project group lookup answered {response.status_code}; "
            "showing no name"
        )
        return None

    for row in rows:
        if isinstance(row, dict) and same_uuid(
            row.get("tdei_project_group_id"), project_group_id
        ):
            name = row.get("name") or row.get("project_group_name")
            return str(name) if name else None
    return None


def evict_user_from_cache(auth_uid: UUID) -> None:
    """
    Evict a user's cached UserInfo object so that their next request re-fetches
    permissions.

    Call this after modifying a user's roles in the OSM DB to ensure the change
    takes effect on their next request rather than after the cache TTL expires.

    Also forgets any fetch for the user already in progress, so its result --
    which may have read the roles before the change -- is not cached, and the
    next request starts a new fetch instead of joining it.
    """
    _user_info_cache.pop(auth_uid, None)
    for key in [k for k in _inflight_fetches if k[0] == auth_uid]:
        del _inflight_fetches[key]


# Every Basic-auth rejection repeats this, because the field placement is the
# thing callers get wrong and a bare "Not authenticated" gives them nothing to
# act on.
# Advertised in the Basic challenge on the proxied OSM surface.
OSM_BASIC_REALM = "TDEI Workspaces"

# Spelled out as a runnable command, because field placement is the whole of
# what a caller can get wrong here.
_BASIC_USAGE_HINT = (
    "Put the workspace id in the HTTP Basic username and the TDEI token in the "
    'password: `curl -u "<workspace id>:$TDEI_TOKEN" <host>/api/...`.'
)


def _basic_auth_error(reason: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=f"{reason} {_BASIC_USAGE_HINT}",
        # Challenge with the scheme the caller was using, so a client that only speaks Basic can
        # correct itself and retry.
        headers={"WWW-Authenticate": f'Basic realm="{OSM_BASIC_REALM}"'},
    )


# Accepted spellings for a workspace id in the Basic username field. The bare
# integer is what the id actually is; the `workspace` forms are there because a
# field labelled "username" invites a word, and all four are unambiguous against
# a JWT (which always contains dots).
_BASIC_WORKSPACE_RE = re.compile(r"^(?:workspace[/_-]?)?(\d+)$", re.IGNORECASE)


def _looks_like_jwt(value: str) -> bool:
    """Rough JWT shape test: three dot-separated parts, header/payload non-empty.

    Used *only* to phrase a better error message -- a username that is clearly
    a token gets told where the token now goes, rather than the generic hint.
    Nothing is accepted or rejected on the strength of it.
    """
    parts = value.split(".")
    return len(parts) >= 3 and bool(parts[0]) and bool(parts[1])


def _token_from_basic(param: str) -> tuple[str, int]:
    """Pull the workspace id and TDEI token out of HTTP Basic credentials.

    One placement: **workspace id as the username, token as the password**.

    A TDEI token is ~1.4KB, and JOSM will not carry that in its username field
    -- it stores the value truncated, and echoes the truncated value back in
    its error dialogs. The workspace id is four digits, and the password field
    has no such trouble. Clients that cannot hold a long username also tend to
    be the ones that cannot be pointed at a URL carrying a `/workspace/{id}/`
    prefix, so having the username name the workspace lets an editor be
    configured against the bare `/api` URL with nothing workspace-specific
    anywhere in it.

    The token used to be accepted in the username instead, mirroring nginx's
    `map $http_authorization { ~^Basic $remote_user; }` and the URI userinfo
    form (`https://<token>@osm.example/...`). That is gone: it never worked for
    the editors Basic exists to serve, it needed the workspace named a second
    way, and two placements is twice the surface to explain and to get wrong.
    A token in the username is now a 401 that says where it moved to.

    Raises `HTTPException` 401 with a reason specific enough to fix, rather
    than a bare "Not authenticated".
    """
    try:
        decoded = base64.b64decode(param).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise _basic_auth_error("The HTTP Basic credentials are not valid base64.")

    username, _, password = decoded.partition(":")

    workspace_match = _BASIC_WORKSPACE_RE.match(username)
    if workspace_match is None:
        # Callers who followed the old convention get told the placement
        # changed, rather than being left to infer it from a generic hint.
        if _looks_like_jwt(username):
            raise _basic_auth_error(
                "The TDEI token goes in the HTTP Basic password now, not the "
                "username; the username names the workspace."
            )
        if not username:
            raise _basic_auth_error("The HTTP Basic credentials carry no username.")
        raise _basic_auth_error(
            f"The HTTP Basic username ({username!r}) is not a workspace id."
        )

    if not password:
        raise _basic_auth_error("The HTTP Basic credentials carry no password.")

    return password, int(workspace_match.group(1))


# Native FastAPI routes (workspaces, users, teams, tasking-*) are all mounted
# under this prefix; everything else falls through to the OSM proxy catch-all.
# Basic auth is an OSM-protocol affordance for third-party editors, so it is
# refused here: this API's own surface -- including the Lead-gated admin
# endpoints -- stays Bearer-only. Path-based because the path is decided by our
# routing, unlike a User-Agent, which the client picks and can forge.
BEARER_ONLY_PATH_PREFIXES = ("/api/v1/",)


# @test: A `Bearer <token>` Authorization header is accepted and yields that token
# @test: A `Basic <base64>` Authorization header yields the password field as the token and the username field as the workspace id
# @test: The workspace id in the Basic username is accepted bare and as workspace/2366, workspace-2366 and workspace_2366, case-insensitively
# @test: A Basic header whose payload is not valid base64 is rejected with 401 naming the specific problem
# @test: A Basic username that is not a workspace id is rejected with a 401 quoting it back, and an empty username says so specifically
# @test: A Basic username that is a JWT is rejected with a 401 saying the token belongs in the password now
# @test: Basic credentials with a workspace id but no password are rejected with 401
# @test: Every Basic-auth rejection tells the caller the token belongs in the username field
# @test: A missing Authorization header, or any other scheme (e.g. Digest), is rejected with 401
# @test: Basic credentials on a BEARER_ONLY_PATH_PREFIXES path are rejected with 401 even when the token is valid
# @test: Bearer credentials are accepted on every path, including the Bearer-only prefixes
class TDEIHTTPBearer(HTTPBearer):
    """Accept the TDEI token as `Bearer <token>`, or as Basic on OSM paths.

    osm-rails/doorkeeper only understands Bearer, so Basic credentials are
    normalized to Bearer here; the OSM proxy re-emits the returned token as
    `Authorization: Bearer <token>` upstream (see `catch_all` in `api/main.py`).

    Basic support exists because third-party OSM editors commonly cannot set a
    custom Authorization scheme. It was specified in the `workspaces-stack`
    nginx.conf, which is not deployed -- the deployed `osm-web` runs lighttpd
    and does no token mapping, so this layer has to own it. See
    `docs/deploy/lighttpd.conf`.

    Because `validate_token` is a single shared dependency, accepting Basic
    would otherwise expose it on *every* authenticated route. It is therefore
    scoped to the proxied OSM surface via `BEARER_ONLY_PATH_PREFIXES`.
    """

    async def __call__(  # type: ignore[override]
        self, request: Request
    ) -> HTTPAuthorizationCredentials | None:
        scheme, param = get_authorization_scheme_param(
            request.headers.get("Authorization")
        )
        basic_allowed = not request.url.path.startswith(BEARER_ONLY_PATH_PREFIXES)

        if scheme.lower() != "basic":
            # No credentials at all, on a path where Basic is the accepted scheme: answer with a
            # Basic challenge. HTTPBearer answers `WWW-Authenticate: Bearer`, which a client that
            # only speaks Basic -- JOSM and other OSM editors -- cannot act on: it never sends its
            # credentials and reports that it could not reach the server. The /api/v1 surface is
            # unaffected, since Basic is not accepted there.
            if not scheme and basic_allowed:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Not authenticated",
                    headers={"WWW-Authenticate": f'Basic realm="{OSM_BASIC_REALM}"'},
                )

            # Bearer (and every rejection path) keeps FastAPI's own behavior.
            return await super().__call__(request)

        if not basic_allowed:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    "HTTP Basic authentication is not accepted on this endpoint. "
                    "Use `Authorization: Bearer <token>`."
                ),
                headers={"WWW-Authenticate": "Bearer"},
            )

        # Raises 401 with an actionable reason if the credentials are unusable.
        token, basic_workspace_id = _token_from_basic(param)
        # The proxy resolves the workspace from several places and has no access
        # to the credentials, so hand it over here rather than re-parsing the
        # header there. Always set, so a stale value cannot survive a request.
        request.state.basic_workspace_id = basic_workspace_id
        # Presented as Bearer so everything downstream sees one shape.
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


security = TDEIHTTPBearer()


# @test: Test that this matches what is described in CLAUDE.md and that the methods on the UserInfo class return the correct values for a given set of project groups and workspace roles
class TdeiProjectGroupRole(StrEnum):
    MEMBER = "member"
    POINT_OF_CONTACT = "poc"
    FLEX_GENERATOR = "flex_data_generator"
    OSW_GENERATOR = "osw_data_generator"
    PATHWAYS_GENERATOR = "pathways_data_generator"


# Workspace types each TDEI project group role may create. MEMBER is absent:
# members can edit workspace data but not create workspaces.
_CREATABLE_WORKSPACE_TYPES: dict[TdeiProjectGroupRole, frozenset[WorkspaceType]] = {
    TdeiProjectGroupRole.POINT_OF_CONTACT: frozenset(WorkspaceType),
    TdeiProjectGroupRole.OSW_GENERATOR: frozenset({WorkspaceType.OSW}),
    TdeiProjectGroupRole.FLEX_GENERATOR: frozenset({WorkspaceType.FLEX}),
    TdeiProjectGroupRole.PATHWAYS_GENERATOR: frozenset({WorkspaceType.PATHWAYS}),
}


class UserInfoPGMembership:
    project_group_name: str
    project_group_id: str
    tdeiRoles: list[TdeiProjectGroupRole]

    def __init__(
        self,
        project_group_name: str,
        project_group_id: str,
        tdeiRoles: list[TdeiProjectGroupRole],
    ):
        self.project_group_name = project_group_name
        self.project_group_id = project_group_id
        self.tdeiRoles = tdeiRoles


# @test: Test that the values populated in this class match the expected values from the JWT and TDEI API responses, and that the methods return the correct roles based on the user's project group memberships and workspace roles
# @test: Test that the osmWorkspaceRoles, accessibleWorkspaceIds, and projectGroups attributes are correctly populated based on the user's roles in the OSM DB and TDEI API responses
# @test: Test that the comments in this doc that describe what is supposed to be in the attributes are accurate and match the actual data being stored in those attributes and what is returned. The comments should be considered authoratative
class UserInfo:
    credentials: str
    user_uuid: UUID
    user_name: str
    token_jti: str  # JWT ID used to detect token rotation on cache hits

    # workspaceId, role from OSM DB
    osmWorkspaceRoles: dict[int, list[WorkspaceUserRoleType]]

    # from tasking manager DB: pgId -> workspaceIds
    accessibleWorkspaceIds: dict[str, list[int]]

    # from TDEI/KeyCloak
    projectGroups: list[UserInfoPGMembership]

    # PG ids that the user has X (or any) membership with
    def getProjectGroupIds(self, withRole="any") -> list[str]:
        pgids = []
        for pg in self.projectGroups:
            if withRole == "any" or pg.tdeiRoles.__contains__(withRole):
                pgids.append(pg.project_group_id)
        return pgids

    # Who can create a workspace of a given type in a PG: POC can create any
    # type; a data generator only its own type (OSW generator -> OSW, Flex
    # generator -> Flex, Pathways generator -> Pathways); a plain member
    # cannot. Roles are a list, so a member who also holds a qualifying role
    # can create.
    # @test: Test that canCreateWorkspace is False for a PG the user only has "member" in, True when "member" is combined with a role that covers the workspace type, and False for a PG the user does not belong to
    # @test: Test that POC can create every workspace type, and each data generator role only its own type (OSW -> OSW, Flex -> Flex, Pathways -> Pathways)
    def canCreateWorkspace(
        self, project_group_id: str, workspace_type: WorkspaceType
    ) -> bool:
        for pg in self.projectGroups:
            if not same_uuid(pg.project_group_id, project_group_id):
                continue
            for role in pg.tdeiRoles:
                if workspace_type in _CREATABLE_WORKSPACE_TYPES.get(role, ()):
                    return True
        return False

    # Creating from a TDEI dataset additionally depends on the dataset: a
    # released dataset may come from any PG (even one the user has no role
    # in), an unreleased one only from the PG the workspace is created in.
    # @test: Test that canCreateWorkspaceFromDataset allows a released dataset from any PG, allows an unreleased dataset only from the target PG, and is False whenever canCreateWorkspace is False
    def canCreateWorkspaceFromDataset(
        self,
        project_group_id: str,
        workspace_type: WorkspaceType,
        dataset: TdeiDataset,
    ) -> bool:
        if not self.canCreateWorkspace(project_group_id, workspace_type):
            return False
        return dataset.is_released or same_uuid(
            dataset.project_group_id, project_group_id
        )

    # we get admin/lead rights in two ways:
    # 1. from OSM DB explicitly
    # 2. from TDEI if user has "point_of_contact" role in any PG that owns the workspace
    def isWorkspaceLead(self, workspaceId: int) -> bool:
        if (
            workspaceId in self.osmWorkspaceRoles
            and WorkspaceUserRoleType.LEAD in self.osmWorkspaceRoles[workspaceId]
        ):
            return True

        for pg in self.projectGroups:
            if TdeiProjectGroupRole.POINT_OF_CONTACT in pg.tdeiRoles:
                if workspaceId in self.accessibleWorkspaceIds.get(
                    pg.project_group_id, []
                ):
                    return True

        return False

    # @test: Test that isProjectGroupPoc is true only for a group where the user holds the poc role, matching ids regardless of case
    def isProjectGroupPoc(self, project_group_id: object) -> bool:
        return any(
            same_uuid(pg.project_group_id, project_group_id)
            and TdeiProjectGroupRole.POINT_OF_CONTACT in pg.tdeiRoles
            for pg in self.projectGroups
        )

    # user has been granted validator rights in OSM DB for this workspace
    def isWorkspaceValidator(self, workspaceId: int) -> bool:
        if (
            workspaceId in self.osmWorkspaceRoles
            and WorkspaceUserRoleType.VALIDATOR in self.osmWorkspaceRoles[workspaceId]
        ):
            return True
        return False

    # user has has any association with a project group that owns the workspace
    def isWorkspaceContributor(self, workspaceId: int) -> bool:
        for pgid, wsids in self.accessibleWorkspaceIds.items():
            if workspaceId in wsids:
                return True
        return False

    def effective_role(self, workspaceId: int) -> WorkspaceUserRoleType:
        if self.isWorkspaceLead(workspaceId):
            return WorkspaceUserRoleType.LEAD
        if self.isWorkspaceValidator(workspaceId):
            return WorkspaceUserRoleType.VALIDATOR
        return WorkspaceUserRoleType.CONTRIBUTOR


# can't use the ORM here since the ORM uses us! (circular dependency)
def get_osm_db_session(
    session: AsyncSession = Depends(get_osm_session),
) -> AsyncSession:
    return session


def get_task_db_session(
    session: AsyncSession = Depends(get_task_session),
) -> AsyncSession:
    return session


# @test: Test that TDEI project group role names are trimmed and lowercased, so "POC" or " poc " grant the same rights as "poc"


def _may_serve_stale(path: str) -> bool:
    """Whether a request may be answered from a stale cache entry.

    Only proxied OSM traffic (`catch_all`): the editor's tile loads, where the
    wait for TDEI was. The pages that show a user's project groups and
    workspaces are under /api/v1/, and someone just added to a project group
    must see it there on their first request after the TTL. On the proxy, a
    refusal decided on a stale entry is re-checked on fresh permissions
    (`fetch_fresh_user_info`), so serving stale only ever delays a removal.
    """
    return not path.startswith("/api/v1/")


def _current_request(request: Request) -> Request:
    """The request, as a dependency, so validate_token can take it after its
    defaulted parameters."""
    return request


async def validate_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    osm_db_session: AsyncSession = Depends(get_osm_db_session),
    task_db_session: AsyncSession = Depends(get_task_db_session),
    request: Request = Depends(_current_request),
) -> UserInfo:
    """
    Dependency that gets the current authenticated user from the TDEI/KeyCloak
    access token and fetches permissions from TDEI APIs.

    We validate the JWT's signature and expiry on every request. The expensive
    TDEI API and DB lookups are cached for the configured TTL and should be
    evicted when a user's role changes via evict_user_from_cache(). After the
    TTL, a proxied OSM request still gets the cached entry (up to
    WS_USER_INFO_SERVE_STALE_SECONDS) while it is refreshed in the background,
    marked with `request.state.user_info_stale`; see `_may_serve_stale`.
    Concurrent requests that must wait for a fetch share one.
    """
    token = credentials.credentials

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = await validate_and_decode_token(token)
    except Exception as e:
        _log_rejected_token(token, f"{type(e).__name__}: {e}")
        raise credentials_exception

    user_id_str: str | None = payload.get("sub")
    if user_id_str is None:
        _log_rejected_token(token, "no sub claim")
        raise credentials_exception

    try:
        user_uuid = UUID(user_id_str)
    except ValueError:
        _log_rejected_token(token, "sub claim is not a UUID")
        raise credentials_exception from None

    current_jti: str = payload.get("jti", "")

    # Cache keyed by user UUID. If the token rotated (new "jti") since we
    # created the cache entry, evict it so we fetch fresh claims:
    #
    entry = _user_info_cache.get(user_uuid)
    if entry is not None and entry.info.token_jti == current_jti:
        age = _now() - entry.fetched_at
        if age < settings.WS_USER_INFO_CACHE_TTL_SECONDS:
            # DEBUG: this is nearly every request. A stale hit (below) stays at INFO.
            logger.debug("Token validation cache hit")
            return entry.info
        if age < settings.WS_USER_INFO_SERVE_STALE_SECONDS and _may_serve_stale(
            request.url.path
        ):
            logger.info("Token validation cache hit (stale); refreshing")
            _refresh_in_background(token, user_uuid, payload)
            request.state.user_info_stale = True
            return entry.info
        # Too old to serve, or not a proxied request: wait for the refresh.
    elif entry is not None:
        logger.info("Token validation cache miss: token rotated")
        # pop, not del: a concurrent request with the same new token may have
        # removed it while this one awaited below.
        _user_info_cache.pop(user_uuid, None)
        # The old token is superseded; revoke its OSM row so it stops
        # authenticating against osm-rails/cgimap before its own exp.
        # TODO: this assumes a single active token per user. Truly concurrent
        # sessions (multiple valid jtis for one user) will flap -- each request
        # revokes the other session's OSM token and reactivates its own via the
        # DO UPDATE upsert. To support multi-session, track multiple active jtis
        # per user (cache + revoke set) instead of a single cached token.
        await _revoke_osm_token(osm_db_session, entry.info.credentials)

    # Cache miss: fetch TDEI roles and DB data, once for all requests waiting
    # on the same user and token.
    return await _fetch_user_info_once(
        user_uuid,
        current_jti,
        lambda: _validate_token_uncached(
            token, user_uuid, payload, osm_db_session, task_db_session
        ),
    )


async def fetch_fresh_user_info(
    token: str, osm_db_session: AsyncSession, task_db_session: AsyncSession
) -> UserInfo:
    """Permissions fetched now, for a request served a stale entry that would
    refuse it: the user may have just been added to the project group.

    Joins a fetch already running for the user and token -- usually the
    background refresh that serving the stale entry started -- since that
    began after the stale entry was found.
    """
    payload = await validate_and_decode_token(token)
    user_uuid = UUID(payload["sub"])
    return await _fetch_user_info_once(
        user_uuid,
        payload.get("jti", ""),
        lambda: _validate_token_uncached(
            token, user_uuid, payload, osm_db_session, task_db_session
        ),
    )


async def _fetch_user_info_once(
    user_uuid: UUID, jti: str, fetch: Callable[[], Awaitable[UserInfo]]
) -> UserInfo:
    """Run `fetch`, or join one already running for this user and token, or
    use an entry fetched within the TTL.

    The first request to miss runs the fetch on its own DB sessions; the rest
    await its result, or its exception (a TDEI refusal is the same refusal for
    all of them). If that first request is cancelled -- the editor aborts tile
    requests when the view moves on -- a waiting request runs the fetch itself
    rather than failing with it.
    """
    key = (user_uuid, jti)
    while True:
        # Another request may have just finished a fetch -- e.g. a background
        # refresh that completed before the proxy re-checked a stale refusal.
        entry = _user_info_cache.get(user_uuid)
        if (
            entry is not None
            and entry.info.token_jti == jti
            and _now() - entry.fetched_at < settings.WS_USER_INFO_CACHE_TTL_SECONDS
        ):
            return entry.info
        pending = _inflight_fetches.get(key)
        if pending is None:
            return await _run_fetch(key, fetch)
        try:
            return await asyncio.shield(pending)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if pending.cancelled() and not (task and task.cancelling()):
                continue  # the request running it went away; take over
            raise


async def _run_fetch(
    key: tuple[UUID, str], fetch: Callable[[], Awaitable[UserInfo]]
) -> UserInfo:
    future: asyncio.Future[UserInfo] = asyncio.get_running_loop().create_future()
    _inflight_fetches[key] = future
    started = _now()
    try:
        info = await fetch()
    except asyncio.CancelledError:
        future.cancel()
        raise
    except BaseException as exc:
        future.set_exception(exc)
        future.exception()  # retrieved, so a fetch nobody joined logs no warning
        raise
    else:
        future.set_result(info)
        # evict_user_from_cache() deregisters the fetch when the user's roles
        # change mid-fetch; its result may predate the change, so don't cache it.
        if _inflight_fetches.get(key) is future:
            _user_info_cache[key[0]] = _CachedUser(info, started)
        return info
    finally:
        if _inflight_fetches.get(key) is future:
            del _inflight_fetches[key]


@asynccontextmanager
async def _background_sessions() -> AsyncIterator[tuple[AsyncSession, AsyncSession]]:
    """(osm, task) sessions for a background refresh.

    Not the request's: those close when its response is sent, which is before
    a background refresh finishes.
    """
    # Same settings as database.py's session factories, built directly because
    # those are typed as returning sync Sessions.
    async with (
        AsyncSession(osm_engine, expire_on_commit=False) as osm,
        AsyncSession(task_engine, expire_on_commit=False) as task,
    ):
        yield osm, task


def _refresh_in_background(token: str, user_uuid: UUID, payload: dict) -> None:
    """Start refreshing a stale cache entry, unless a refresh is under way."""
    key = (user_uuid, payload.get("jti", ""))
    if key in _refreshing or key in _inflight_fetches:
        return
    _refreshing.add(key)
    task = asyncio.create_task(_refresh(token, user_uuid, payload))
    _refresh_tasks.add(task)

    def _done(t: "asyncio.Task[None]") -> None:
        _refresh_tasks.discard(t)
        _refreshing.discard(key)

    task.add_done_callback(_done)


async def _refresh(token: str, user_uuid: UUID, payload: dict) -> None:
    try:
        async with _background_sessions() as (osm, task):
            await _fetch_user_info_once(
                user_uuid,
                payload.get("jti", ""),
                lambda: _validate_token_uncached(token, user_uuid, payload, osm, task),
            )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        # TDEI refused the token, or something failed. Stop serving the stale
        # entry, so the user's next request fetches in the foreground and gets
        # the real answer (a 401, or the error) itself.
        _user_info_cache.pop(user_uuid, None)
        detail = e.detail if isinstance(e, HTTPException) else repr(e)
        logger.warning(f"Background refresh of user {user_uuid} failed: {detail}")


# What OSM's ``User`` model (workspaces-openstreetmap-website,
# app/models/user.rb) accepts as a display_name. Rows this service inserts skip
# those validations, but a row that fails them breaks Rails operations that
# re-validate the user, and the website's own provisioning (``PUT
# /api/0.6/user/{auth_uid}``) silently keeps the old name when the new one fails.
# The url_safe characters, plus control characters:
_OSM_DISPLAY_NAME_BAD_CHARS = re.compile(
    r"[/;.,?%#\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ufffe\uffff]"
)
_OSM_RESERVED_DISPLAY_NAMES = frozenset(
    {
        "new",
        "terms",
        "save",
        "confirm",
        "confirm-email",
        "go_public",
        "reset-password",
        "forgot-password",
        "suspended",
    }
)
_OSM_USER_N_DISPLAY_NAME = re.compile(r"^user_\d+$", re.IGNORECASE)
_EMAIL_SHAPED = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# @test: A person's name is used as is when OSM would accept it
# @test: Characters OSM rejects in a display name (/;.,?%#) become spaces, and runs of whitespace collapse, e.g. "J. R. R. Tolkien" -> "J R R Tolkien"
# @test: An email address, a missing or blank name, a name under 3 characters, a reserved word (e.g. "new") and "user_<n>" give None
def osm_display_name_from(name: str | None) -> str | None:
    """A display name OSM will accept, made from a person's name, or ``None``
    if there is nothing usable. An email address never qualifies: the OSM
    display name is public."""
    if not name or _EMAIL_SHAPED.match(name.strip()):
        return None
    cleaned = " ".join(_OSM_DISPLAY_NAME_BAD_CHARS.sub(" ", name).split())
    cleaned = cleaned[:255].rstrip()
    if (
        len(cleaned) < 3
        or cleaned.lower() in _OSM_RESERVED_DISPLAY_NAMES
        or _OSM_USER_N_DISPLAY_NAME.match(cleaned)
    ):
        return None
    return cleaned


def _osm_display_name_candidates(name: str | None, auth_uid: str) -> list[str]:
    """Display names to try for a user, best first. The fallbacks add part of
    the user's ``auth_uid`` (their TDEI id, not personal data) to stay unique."""
    short_id = auth_uid.replace("-", "")[:8]
    base = osm_display_name_from(name)
    if base:
        return [base, f"{base[:246]} {short_id}"]
    return [f"TDEI user {short_id}", f"TDEI user {auth_uid}"]


# @test: Returns the person's name when no other user has it
# @test: Returns the name with part of the auth_uid added when another user has the name, compared case-insensitively
# @test: Returns a "TDEI user <id>" name when there is no usable name, e.g. the name is an email address
async def choose_osm_display_name(
    session: AsyncSession, *, name: str | None, auth_uid: str
) -> str:
    """The display name to give a TDEI user's OSM ``users`` row: their name, if
    OSM would accept it and no other user has it, else a fallback. Never their
    email address.

    ``display_name`` is unique, and OSM compares it case-insensitively after
    NFKC normalisation (``normalized_uniqueness``), so this does too, with the
    expression ``users_display_name_canonical_idx`` indexes."""
    candidates = _osm_display_name_candidates(name, auth_uid)
    for candidate in candidates:
        taken = (
            await session.execute(
                text(
                    "SELECT 1 FROM public.users "
                    "WHERE lower(NORMALIZE(display_name, NFKC)) "
                    "= lower(NORMALIZE(:name, NFKC)) "
                    "AND auth_uid IS DISTINCT FROM :auth_uid LIMIT 1"
                ),
                {"name": candidate, "auth_uid": auth_uid},
            )
        ).first()
        if taken is None:
            return candidate
    # The last candidate holds the whole auth_uid, so it is as good as unique.
    return candidates[-1]


async def _ensure_osm_user(
    session: AsyncSession,
    *,
    auth_uid: str,
    email: str | None,
    display_name: str,
) -> int | None:
    """Idempotently provision an OSM ``users`` row (auth_provider ``TDEI``) and
    return its id. ``email`` is synthesised when absent -- the column is UNIQUE
    and NOT NULL."""
    await session.execute(
        text(
            "INSERT INTO public.users (auth_uid, email, display_name, auth_provider, "
            "status, pass_crypt, data_public, email_valid, terms_seen, "
            "creation_time, terms_agreed, tou_agreed) "
            "VALUES (:auth_uid, :email, :name, 'TDEI', 'active', :pass_crypt, "
            "true, true, true, (now() at time zone 'utc'), "
            "(now() at time zone 'utc'), (now() at time zone 'utc')) "
            "ON CONFLICT (auth_uid) DO NOTHING"
        ),
        {
            "auth_uid": auth_uid,
            "email": email or f"{auth_uid}@tdei.invalid",
            "name": display_name,
            # OSM's User model validates pass_crypt length 8..255. TDEI manages
            # auth, so this is a throwaway that just satisfies that rule (a too-
            # short value makes the user invalid and breaks Rails operations
            # that re-validate it via `validates :author, :associated => true`,
            # e.g. posting a changeset comment).
            "pass_crypt": secrets.token_hex(16),
        },
    )
    row = (
        await session.execute(
            text(
                "SELECT id FROM public.users "
                "WHERE auth_provider = 'TDEI' AND auth_uid = :auth_uid"
            ),
            {"auth_uid": auth_uid},
        )
    ).first()
    if row is None:
        # The INSERT above conflicts on auth_uid alone, so a pre-existing row
        # under a different auth_provider inserts nothing and matches nothing
        # here -- silently, which is why this is worth a line.
        logger.warning(
            "No OSM users row for auth_uid %s with auth_provider 'TDEI'; "
            "the token bridge cannot continue",
            auth_uid,
        )
        return None
    return row[0]


async def _ensure_osm_oauth_application(session: AsyncSession) -> int | None:
    """Ensure the doorkeeper application the mirrored tokens belong to exists,
    creating it (owned by a dedicated system user) if needed. Idempotent by the
    configured client uid; returns the application id."""
    owner_id = await _ensure_osm_user(
        session,
        auth_uid=settings.WS_OSM_SYSTEM_USER_AUTH_UID,
        email=settings.WS_OSM_SYSTEM_USER_EMAIL,
        display_name=settings.WS_OSM_SYSTEM_USER_DISPLAY_NAME,
    )
    if owner_id is None:
        logger.warning(
            "Could not resolve the OSM system user (auth_uid %s), so the "
            "doorkeeper application could not be resolved either",
            settings.WS_OSM_SYSTEM_USER_AUTH_UID,
        )
        return None
    await session.execute(
        text(
            "INSERT INTO public.oauth_applications (owner_type, owner_id, name, uid, "
            "secret, redirect_uri, scopes, confidential, created_at, updated_at) "
            "VALUES ('User', :owner_id, :name, :uid, :secret, "
            "'urn:ietf:wg:oauth:2.0:oob', :scopes, true, "
            "(now() at time zone 'utc'), (now() at time zone 'utc')) "
            "ON CONFLICT (uid) DO NOTHING"
        ),
        {
            "owner_id": owner_id,
            "name": "Workspaces Backend",
            "uid": settings.WS_OSM_OAUTH_CLIENT_UID,
            # Never used (tokens are inserted directly rather than issued via the
            # OAuth flow), but the column is NOT NULL.
            "secret": secrets.token_hex(32),
            "scopes": settings.WS_OSM_OAUTH_SCOPES,
        },
    )
    row = (
        await session.execute(
            text("SELECT id FROM public.oauth_applications WHERE uid = :uid"),
            {"uid": settings.WS_OSM_OAUTH_CLIENT_UID},
        )
    ).first()
    if row is None:
        logger.warning(
            "No oauth_applications row for uid %s even after upserting it",
            settings.WS_OSM_OAUTH_CLIENT_UID,
        )
        return None
    return row[0]


# @test: A new caller's users row gets a display name from the token's name claim, never the email, via choose_osm_display_name
# @test: A caller whose display name is their own email address gets it replaced, after the token is committed
# @test: A caller whose display name is their own "TDEI user <id>" fallback gets their name once the token carries a usable one, and no UPDATE runs while it still doesn't
# @test: A caller whose display name is neither their email nor their own fallback (including another user's fallback) is left alone
# @test: A failure while replacing a placeholder display name is logged and rolled back without undoing the mirrored token
async def _bridge_token_to_osm(
    session: AsyncSession,
    *,
    user_uuid: UUID,
    name: str | None,
    email: str | None,
    token: str,
    exp: int | None,
) -> None:
    """Mirror a validated TDEI token into the OSM database so osm-rails
    (doorkeeper) and cgimap authenticate it through their standard OAuth2 path,
    with no custom JWT handling required in those services.

    Auto-provisions everything it needs: the doorkeeper ``oauth_applications``
    row (owned by a dedicated system user), the caller's ``users`` row, and a
    plaintext ``oauth_access_tokens`` row -- no manual OSM setup. Doorkeeper
    stores tokens plaintext (``SecretStoring::Plain``), so the raw JWT matches on
    lookup for both osm-rails and cgimap; ``expires_in`` tracks the JWT's ``exp``.

    ``name`` is the token's ``name`` claim, the person's name. A new ``users``
    row's display name comes from it (``choose_osm_display_name``), as the
    frontend's provisioning does. It used to come from ``preferred_username``,
    which in TDEI is the email address, so users who never signed in to the
    website have their email as their public display name; this replaces it,
    and likewise a "TDEI user <id>" fallback once the name is usable.

    No-op unless ``WS_OSM_TOKEN_BRIDGE_ENABLED``. Best-effort: a failure here
    must not break token validation -- the ``/api/v1`` routes keep working; only
    the proxied OSM calls would 401 until the row exists.
    """
    if not settings.WS_OSM_TOKEN_BRIDGE_ENABLED:
        logger.info("OSM token bridge is disabled; token not mirrored")
        return

    try:
        app_id = await _ensure_osm_oauth_application(session)
        if app_id is None:
            logger.warning(
                "OSM token bridge: no doorkeeper application id; token not mirrored"
            )
            return
        display_name = await choose_osm_display_name(
            session, name=name, auth_uid=str(user_uuid)
        )
        user_id = await _ensure_osm_user(
            session, auth_uid=str(user_uuid), email=email, display_name=display_name
        )
        if user_id is None:
            logger.warning("OSM token bridge: no OSM user id; token not mirrored")
            return

        expires_in = max(0, exp - int(time.time())) if exp else None
        await session.execute(
            text(
                "INSERT INTO public.oauth_access_tokens (application_id, "
                "resource_owner_id, token, scopes, created_at, expires_in) "
                "VALUES (:app_id, :user_id, :token, :scopes, "
                "(now() at time zone 'utc'), :expires_in) "
                # Re-presenting a token reactivates it: refresh the expiry to
                # track this validation and clear any prior revocation, so a
                # token revoked on rotation heals if it is used again.
                "ON CONFLICT (token) DO UPDATE SET "
                "resource_owner_id = EXCLUDED.resource_owner_id, "
                "scopes = EXCLUDED.scopes, "
                "created_at = EXCLUDED.created_at, "
                "expires_in = EXCLUDED.expires_in, "
                "revoked_at = NULL"
            ),
            {
                "app_id": app_id,
                "user_id": user_id,
                "token": token,
                "scopes": settings.WS_OSM_OAUTH_SCOPES,
                "expires_in": expires_in,
            },
        )
        await session.commit()
        logger.info(
            "Mirrored TDEI token into OSM oauth_access_tokens for OSM user id %s",
            user_id,
        )
    except Exception as e:
        # Never fail auth on a bridge error; the OSM row just won't exist yet.
        logger.warning(
            "Failed to bridge TDEI token into OSM oauth_access_tokens: %s", e
        )
        await session.rollback()
        return

    await _replace_placeholder_display_name(session, auth_uid=str(user_uuid), name=name)


# A display name standing in for a real one: the user's own email (written by
# older code), or their own "TDEI user <id>" fallback (no usable name when the
# row was named, or renamed from an email by migration fa999ee63d39).
_PLACEHOLDER_DISPLAY_NAME_SQL = (
    "(lower(display_name) = lower(email) "
    "OR display_name IN (:short_fallback, :full_fallback))"
)


async def _replace_placeholder_display_name(
    session: AsyncSession, *, auth_uid: str, name: str | None
) -> None:
    """Give a user whose OSM display name is a placeholder (their own email
    address or "TDEI user <id>" fallback) a real one. Only those are touched,
    so a name set any other way (e.g. by the frontend's provisioning) is kept.
    Runs after the token is committed and never raises, so it can't stand in
    the way of OSM authentication."""
    short_fallback, full_fallback = _osm_display_name_candidates(None, auth_uid)
    params = {
        "auth_uid": auth_uid,
        "short_fallback": short_fallback,
        "full_fallback": full_fallback,
    }
    try:
        row = (
            await session.execute(
                text(
                    "SELECT display_name FROM public.users "
                    "WHERE auth_provider = 'TDEI' AND auth_uid = :auth_uid "
                    f"AND {_PLACEHOLDER_DISPLAY_NAME_SQL}"
                ),
                params,
            )
        ).first()
        if row is None:
            return
        display_name = await choose_osm_display_name(
            session, name=name, auth_uid=auth_uid
        )
        # Still no usable name: the fallback is what it already has.
        if display_name == row[0]:
            return
        await session.execute(
            text(
                "UPDATE public.users SET display_name = :display_name "
                "WHERE auth_provider = 'TDEI' AND auth_uid = :auth_uid "
                f"AND {_PLACEHOLDER_DISPLAY_NAME_SQL}"
            ),
            {**params, "display_name": display_name},
        )
        await session.commit()
        logger.info("Replaced the placeholder display name of OSM user %s", auth_uid)
    except Exception as e:
        logger.warning(
            "Failed to replace the placeholder display name of OSM user %s: %s",
            auth_uid,
            e,
        )
        await session.rollback()


async def _revoke_osm_token(session: AsyncSession, token: str) -> None:
    """Revoke a superseded token's OSM ``oauth_access_tokens`` row (best-effort).

    Called when a user's token rotates (new ``jti``) so the previous JWT stops
    authenticating against osm-rails/cgimap before its own ``exp`` rather than
    lingering until it expires. No-op unless the bridge is enabled.

    Note: OSM/cgimap are reachable only *through* this proxy, and every request
    first passes ``validate_token`` -- so a TDEI-revoked token is already
    rejected upstream. This revocation is defense-in-depth for the superseded
    token and keeps the OSM token store tidy.
    """
    if not settings.WS_OSM_TOKEN_BRIDGE_ENABLED:
        return
    try:
        await session.execute(
            text(
                "UPDATE public.oauth_access_tokens "
                "SET revoked_at = (now() at time zone 'utc') "
                "WHERE token = :token AND revoked_at IS NULL"
            ),
            {"token": token},
        )
        await session.commit()
    except Exception as e:
        logger.warning("Failed to revoke superseded OSM token: %s", e)
        await session.rollback()


async def _validate_token_uncached(
    token: str,
    user_uuid: UUID,
    payload: dict,
    osm_db_session: AsyncSession,
    task_db_session: AsyncSession,
) -> UserInfo:
    logger.info("Starting validation of token")

    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
    }

    r = UserInfo()
    r.user_uuid = user_uuid
    r.credentials = token
    r.token_jti = payload.get("jti", "")
    r.user_name = payload.get("preferred_username", "unknown")

    # get user's project groups and roles from TDEI
    pgs = []

    client = _tdei_client
    if client is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="TDEI client is not initialized",
        )

    try:
        response = await client.get(
            f"project-group-roles/{user_uuid}",
            headers=headers,
            params={"page_no": 1, "page_size": 1000},
        )
    except httpx.RequestError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not reach TDEI backend",
        ) from None

    # token is not valid or server unavailable
    if response.status_code != 200:
        _log_rejected_token(
            token, f"TDEI answered {response.status_code} for its project groups"
        )
        raise credentials_exception

    try:
        pg_data = response.json()
    except Exception:
        raise credentials_exception

    for i in pg_data:
        pgs.append(
            UserInfoPGMembership(
                project_group_id=i["tdei_project_group_id"],
                project_group_name=i["project_group_name"],
                # Normalized so "POC" or " poc" still match TdeiProjectGroupRole,
                # as the frontend's hasCreationRole does. Roles we don't model
                # (e.g. tdei-admin) grant nothing here, so they're dropped.
                tdeiRoles=[
                    TdeiProjectGroupRole(role)
                    for r in i.get("roles") or []
                    if (role := str(r).strip().lower()) in TdeiProjectGroupRole
                ],
            )
        )

    r.projectGroups = pgs

    # workspaces within our set of PGs from tasking manager DB
    pgids = [pg.project_group_id for pg in pgs]
    result = await task_db_session.execute(
        text(
            'SELECT "tdeiProjectGroupId", id FROM workspaces WHERE "tdeiProjectGroupId" = ANY(:pgids)'
        ),
        {"pgids": pgids},
    )
    accessibleWorkspaces = list(result.mappings().all())
    r.accessibleWorkspaceIds = {}
    for i in accessibleWorkspaces:
        pgid = str(i["tdeiProjectGroupId"])  # SQLAlchemy outputs UUID
        wsid = i["id"]
        if pgid not in r.accessibleWorkspaceIds:
            r.accessibleWorkspaceIds[pgid] = []
        r.accessibleWorkspaceIds[pgid].append(wsid)

    # workspace roles from OSM DB
    result = await osm_db_session.execute(
        text("SELECT workspace_id, role FROM user_workspace_roles \
                                               WHERE user_auth_uid = :auth_uid"),
        {"auth_uid": str(r.user_uuid)},
    )
    workspaceRoles = list(result.mappings().all())

    osmRoles = {}
    for i in workspaceRoles:
        if i["workspace_id"] not in osmRoles:
            osmRoles[i["workspace_id"]] = []
        osmRoles[i["workspace_id"]].append(i["role"])
    r.osmWorkspaceRoles = osmRoles

    # Mirror this validated token into the OSM DB so proxied OSM/cgimap calls
    # authenticate via the standard OAuth2 path. No-op unless configured.
    await _bridge_token_to_osm(
        osm_db_session,
        user_uuid=user_uuid,
        name=payload.get("name"),
        email=payload.get("email"),
        token=token,
        exp=payload.get("exp"),
    )

    logger.info("Finished validation of token")

    return r
