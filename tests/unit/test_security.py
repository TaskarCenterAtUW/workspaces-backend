"""Tests for api/core/security.py.

Covers the @test comments on the module / UserInfo / validate_token:
- the permission structure matches CLAUDE.md
- UserInfo methods return correct values for given PG/workspace roles
- attributes are populated correctly from JWT + TDEI + DB data
- network failures are handled gracefully (typed HTTP errors, no false success)
- the user-info cache works and evicts on token rotation / explicit eviction
"""

import asyncio
import logging
from base64 import b64encode
from contextlib import asynccontextmanager
from typing import cast
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import jwt as pyjwt
import pytest
from fastapi import HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from sqlmodel.ext.asyncio.session import AsyncSession

import api.core.security as sec
from api.src.users.schemas import WorkspaceUserRoleType
from api.src.workspaces.schemas import WorkspaceType
from tests.support import factories, fakes

USER_ID = "22222222-2222-2222-2222-222222222222"


def _reset_cache_state():
    sec._user_info_cache.clear()
    sec._inflight_fetches.clear()
    sec._refreshing.clear()


@pytest.fixture(autouse=True)
async def clear_cache():
    _reset_cache_state()
    yield
    for task in list(sec._refresh_tasks):
        task.cancel()
    await asyncio.gather(*sec._refresh_tasks, return_exceptions=True)
    _reset_cache_state()


def _creds(token="tok"):
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _req(path="/api/0.6/map.json"):
    """The request validate_token runs for: a proxied OSM path unless given."""
    return Request({"type": "http", "headers": [], "method": "GET", "path": path})


class _FakeResp:
    def __init__(self, status_code=200, data=None, raises=False):
        self.status_code = status_code
        self._data = data
        self._raises = raises

    def json(self):
        if self._raises:
            raise ValueError("bad json")
        return self._data


class _FakeTdeiClient:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    async def get(self, *args, **kwargs):
        if self._exc is not None:
            raise self._exc
        return self._resp


# --- CLAUDE.md permission structure ---------------------------------------


def test_permission_structure_matches_claude_md():
    # POC ("Project Group Admin") -> lead on workspaces the group owns.
    poc = factories.make_user_info(
        project_group_ids=["pg"],
        poc_group_ids=("pg",),
        accessible_workspace_ids={"pg": [1]},
    )
    assert poc.isWorkspaceLead(1) is True

    # Lead granted via Workspaces setting (an OSM-DB role).
    lead = factories.make_user_info(
        osm_workspace_roles={1: [WorkspaceUserRoleType.LEAD]}
    )
    assert lead.effective_role(1) == WorkspaceUserRoleType.LEAD

    # Validator granted via Workspaces setting.
    validator = factories.make_user_info(
        osm_workspace_roles={1: [WorkspaceUserRoleType.VALIDATOR]}
    )
    assert validator.effective_role(1) == WorkspaceUserRoleType.VALIDATOR

    # Contributor implied by project-group membership.
    contributor = factories.make_user_info(accessible_workspace_ids={"pg": [1]})
    assert contributor.isWorkspaceContributor(1) is True
    assert contributor.effective_role(1) == WorkspaceUserRoleType.CONTRIBUTOR


def test_effective_role_precedence_lead_over_validator():
    user = factories.make_user_info(
        osm_workspace_roles={
            1: [WorkspaceUserRoleType.VALIDATOR, WorkspaceUserRoleType.LEAD]
        }
    )
    assert user.effective_role(1) == WorkspaceUserRoleType.LEAD


def test_tdei_role_enum_values():
    assert sec.TdeiProjectGroupRole.POINT_OF_CONTACT == "poc"
    assert sec.TdeiProjectGroupRole.MEMBER == "member"


# --- validate_token: success + attribute population ------------------------


async def _run_validate(monkeypatch, *, payload, tdei, task, osm):
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value=payload)
    )
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    return await sec.validate_token(
        _creds(),
        cast(AsyncSession, osm),
        cast(AsyncSession, task),
        _req(),
    )


async def test_validate_token_populates_attributes(monkeypatch):
    pg_id = "pg-1"
    tdei = _FakeTdeiClient(
        _FakeResp(
            200,
            [
                {
                    "tdei_project_group_id": pg_id,
                    "project_group_name": "PG One",
                    "roles": ["poc"],
                }
            ],
        )
    )
    task = fakes.FakeSession(fakes.mappings({"tdeiProjectGroupId": pg_id, "id": 5}))
    osm = fakes.FakeSession(fakes.mappings({"workspace_id": 5, "role": "lead"}))

    info = await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "j1", "preferred_username": "alice"},
        tdei=tdei,
        task=task,
        osm=osm,
    )

    assert info.user_uuid == UUID(USER_ID)
    assert info.user_name == "alice"
    assert info.getProjectGroupIds() == [pg_id]
    assert info.accessibleWorkspaceIds == {pg_id: [5]}
    assert info.osmWorkspaceRoles == {5: ["lead"]}
    assert info.isWorkspaceLead(5) is True


async def test_validate_token_normalizes_role_names(monkeypatch):
    pg_id = "pg-1"
    tdei = _FakeTdeiClient(
        _FakeResp(
            200,
            [
                {
                    "tdei_project_group_id": pg_id,
                    "project_group_name": "PG One",
                    "roles": [" POC ", "OSW_Data_Generator"],
                }
            ],
        )
    )
    task = fakes.FakeSession(fakes.mappings({"tdeiProjectGroupId": pg_id, "id": 5}))
    osm = fakes.FakeSession(fakes.mappings())

    info = await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "j1", "preferred_username": "alice"},
        tdei=tdei,
        task=task,
        osm=osm,
    )

    assert info.projectGroups[0].tdeiRoles == [
        sec.TdeiProjectGroupRole.POINT_OF_CONTACT,
        sec.TdeiProjectGroupRole.OSW_GENERATOR,
    ]
    assert info.isWorkspaceLead(5) is True
    assert info.canCreateWorkspace(pg_id, WorkspaceType.FLEX) is True


# --- validate_token: graceful failure handling -----------------------------


async def test_malformed_token_returns_401(monkeypatch):
    async def boom(_t):
        raise ValueError("bad token")

    monkeypatch.setattr(sec, "validate_and_decode_token", boom)
    with pytest.raises(HTTPException) as exc:
        await sec.validate_token(
            _creds(),
            cast(AsyncSession, fakes.FakeSession()),
            cast(AsyncSession, fakes.FakeSession()),
            _req(),
        )
    assert exc.value.status_code == 401


async def test_missing_sub_returns_401(monkeypatch):
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value={"jti": "j"})
    )
    with pytest.raises(HTTPException) as exc:
        await sec.validate_token(
            _creds(),
            cast(AsyncSession, fakes.FakeSession()),
            cast(AsyncSession, fakes.FakeSession()),
            _req(),
        )
    assert exc.value.status_code == 401


async def test_invalid_uuid_sub_returns_401(monkeypatch):
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value={"sub": "not-a-uuid"})
    )
    with pytest.raises(HTTPException) as exc:
        await sec.validate_token(
            _creds(),
            cast(AsyncSession, fakes.FakeSession()),
            cast(AsyncSession, fakes.FakeSession()),
            _req(),
        )
    assert exc.value.status_code == 401


async def test_tdei_network_error_returns_502(monkeypatch):
    tdei = _FakeTdeiClient(exc=httpx.ConnectError("down"))
    with pytest.raises(HTTPException) as exc:
        await _run_validate(
            monkeypatch,
            payload={"sub": USER_ID, "jti": "j"},
            tdei=tdei,
            task=fakes.FakeSession(),
            osm=fakes.FakeSession(),
        )
    assert exc.value.status_code == 502


async def test_tdei_non_200_returns_401(monkeypatch):
    tdei = _FakeTdeiClient(_FakeResp(403, None))
    with pytest.raises(HTTPException) as exc:
        await _run_validate(
            monkeypatch,
            payload={"sub": USER_ID, "jti": "j"},
            tdei=tdei,
            task=fakes.FakeSession(),
            osm=fakes.FakeSession(),
        )
    assert exc.value.status_code == 401


async def test_tdei_bad_json_returns_401(monkeypatch):
    tdei = _FakeTdeiClient(_FakeResp(200, raises=True))
    with pytest.raises(HTTPException) as exc:
        await _run_validate(
            monkeypatch,
            payload={"sub": USER_ID, "jti": "j"},
            tdei=tdei,
            task=fakes.FakeSession(),
            osm=fakes.FakeSession(),
        )
    assert exc.value.status_code == 401


# --- validate_token: every 401 says why, without the token ------------------


@pytest.fixture(autouse=True)
def _fresh_rejection_log():
    sec._rejection_log.clear()
    yield
    sec._rejection_log.clear()


def _jwt(**claims):
    return pyjwt.encode(
        claims, "test-secret-long-enough-for-hs256-keys", algorithm="HS256"
    )


async def _refuse(token):
    with pytest.raises(HTTPException) as exc:
        await sec.validate_token(
            _creds(token),
            cast(AsyncSession, fakes.FakeSession()),
            cast(AsyncSession, fakes.FakeSession()),
            _req(),
        )
    assert exc.value.status_code == 401


def _rejections(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if "Rejected bearer token" in r.getMessage()
    ]


async def test_a_refused_token_is_logged_with_its_reason_and_claims(
    monkeypatch, caplog
):
    token = _jwt(
        sub=USER_ID, jti="jti-123", exp=1790406000, iat=1790319600, iss="https://tdei"
    )

    async def expired(_t):
        raise pyjwt.ExpiredSignatureError("Signature has expired")

    monkeypatch.setattr(sec, "validate_and_decode_token", expired)
    await _refuse(token)

    (line,) = _rejections(caplog)
    assert "ExpiredSignatureError: Signature has expired" in line
    assert "jti=jti-123" in line and "exp=2026-09-26T07:00:00Z" in line
    assert token not in line


async def test_a_lost_token_is_logged_as_the_value_the_client_sent(monkeypatch, caplog):
    async def undecodable(_t):
        raise pyjwt.DecodeError("Not enough segments")

    monkeypatch.setattr(sec, "validate_and_decode_token", undecodable)
    await _refuse("null")

    (line,) = _rejections(caplog)
    assert "value 'null'" in line


async def test_a_token_refused_repeatedly_is_logged_once_a_minute(monkeypatch, caplog):
    async def bad(_t):
        raise pyjwt.InvalidSignatureError("Signature verification failed")

    monkeypatch.setattr(sec, "validate_and_decode_token", bad)
    clock = [1000.0]
    monkeypatch.setattr(sec.time, "monotonic", lambda: clock[0])
    token = _jwt(sub=USER_ID, jti="j")

    for _ in range(50):
        await _refuse(token)
    assert len(_rejections(caplog)) == 1

    clock[0] += sec._REJECTION_LOG_WINDOW_S
    await _refuse(token)
    lines = _rejections(caplog)
    assert len(lines) == 2 and "refused 49 more times" in lines[1]


async def test_the_first_refusal_is_logged_on_a_freshly_started_host(
    monkeypatch, caplog
):
    # monotonic() counts from boot, so it reads under a minute on a new host.
    monkeypatch.setattr(sec.time, "monotonic", lambda: 5.0)
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value={"jti": "j"})
    )
    await _refuse("tok")
    assert len(_rejections(caplog)) == 1


async def test_missing_sub_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value={"jti": "j"})
    )
    await _refuse("tok")
    assert "no sub claim" in _rejections(caplog)[0]


async def test_tdei_refusal_is_logged(monkeypatch, caplog):
    with pytest.raises(HTTPException):
        await _run_validate(
            monkeypatch,
            payload={"sub": USER_ID, "jti": "j"},
            tdei=_FakeTdeiClient(_FakeResp(403, None)),
            task=fakes.FakeSession(),
            osm=fakes.FakeSession(),
        )
    assert "TDEI answered 403" in _rejections(caplog)[0]


async def test_uninitialized_tdei_client_returns_503(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _run_validate(
            monkeypatch,
            payload={"sub": USER_ID, "jti": "j"},
            tdei=None,
            task=fakes.FakeSession(),
            osm=fakes.FakeSession(),
        )
    assert exc.value.status_code == 503


# --- caching ---------------------------------------------------------------


async def test_cache_hit_skips_refetch(monkeypatch):
    pg_id = "pg-1"

    def fresh_tdei():
        return _FakeTdeiClient(
            _FakeResp(
                200,
                [
                    {
                        "tdei_project_group_id": pg_id,
                        "project_group_name": "PG",
                        "roles": ["member"],
                    }
                ],
            )
        )

    # First call populates the cache.
    await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "j1"},
        tdei=fresh_tdei(),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    # Second call with the same jti must NOT hit TDEI again: a raising client
    # proves the cached entry is returned without a refetch.
    monkeypatch.setattr(
        sec, "_tdei_client", _FakeTdeiClient(exc=httpx.ConnectError("x"))
    )
    monkeypatch.setattr(
        sec,
        "validate_and_decode_token",
        AsyncMock(return_value={"sub": USER_ID, "jti": "j1"}),
    )
    info = await sec.validate_token(
        _creds(),
        cast(AsyncSession, fakes.FakeSession()),
        cast(AsyncSession, fakes.FakeSession()),
        _req(),
    )
    assert info.user_uuid == UUID(USER_ID)


async def test_cache_evicts_on_token_rotation(monkeypatch):
    pg_id = "pg-1"

    def tdei_with_role(role):
        return _FakeTdeiClient(
            _FakeResp(
                200,
                [
                    {
                        "tdei_project_group_id": pg_id,
                        "project_group_name": "PG",
                        "roles": [role],
                    }
                ],
            )
        )

    await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "j1"},
        tdei=tdei_with_role("member"),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    # New jti -> stale entry evicted, fresh fetch performed.
    info = await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "j2"},
        tdei=tdei_with_role("poc"),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )
    assert sec.TdeiProjectGroupRole.POINT_OF_CONTACT in info.projectGroups[0].tdeiRoles


async def test_expired_cache_reloads_same_token_project_group_access(monkeypatch):
    """With serving stale off, a request after the TTL waits for fresh roles."""
    pg_id = "pg-1"
    clock = _use_clock(monkeypatch)
    monkeypatch.setattr(sec.settings, "WS_USER_INFO_SERVE_STALE_SECONDS", 0)

    await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "same-token"},
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )
    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1

    monkeypatch.setattr(
        sec,
        "_tdei_client",
        _FakeTdeiClient(
            _FakeResp(
                200,
                [
                    {
                        "tdei_project_group_id": pg_id,
                        "project_group_name": "New PG",
                        "roles": ["poc"],
                    }
                ],
            )
        ),
    )
    task = fakes.FakeSession(fakes.mappings({"tdeiProjectGroupId": pg_id, "id": 5}))
    refreshed = await _run_validate(
        monkeypatch,
        payload={"sub": USER_ID, "jti": "same-token"},
        tdei=sec._tdei_client,
        task=task,
        osm=fakes.FakeSession(fakes.mappings()),
    )

    assert refreshed.getProjectGroupIds() == [pg_id]
    assert refreshed.accessibleWorkspaceIds == {pg_id: [5]}
    assert refreshed.isWorkspaceLead(5) is True


def test_evict_user_from_cache_removes_entry():
    uid = UUID(USER_ID)
    sentinel = factories.make_user_info(user_id=USER_ID)
    sec._user_info_cache[uid] = sec._CachedUser(sentinel, sec._now())
    assert uid in sec._user_info_cache

    sec.evict_user_from_cache(uid)
    assert uid not in sec._user_info_cache

    # Evicting an absent key is a no-op (no KeyError).
    sec.evict_user_from_cache(uid)


# --- serving stale entries; one fetch per user and token --------------------


def _use_clock(monkeypatch, start=1000.0):
    """Drive the cache's clock by hand. Returns a one-element list to advance."""
    clock = [start]
    monkeypatch.setattr(sec, "_now", lambda: clock[0])
    return clock


def _pg_rows(role="poc", pg_id="pg-1"):
    return [
        {"tdei_project_group_id": pg_id, "project_group_name": "PG", "roles": [role]}
    ]


class _GatedTdeiClient:
    """Answers each GET after `release` is set, counting calls.

    `answers` are returned in order (the last one repeats); an Exception
    instance is raised instead of returned.
    """

    def __init__(self, *answers):
        self.calls = 0
        self.called = asyncio.Event()
        self.release = asyncio.Event()
        self._answers = list(answers)

    async def get(self, *args, **kwargs):
        self.calls += 1
        self.called.set()
        await self.release.wait()
        answer = self._answers[min(self.calls, len(self._answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def aclose(self):
        pass


def _validate_with(monkeypatch, payload, request=None):
    monkeypatch.setattr(
        sec, "validate_and_decode_token", AsyncMock(return_value=payload)
    )
    return sec.validate_token(
        _creds(),
        cast(AsyncSession, fakes.FakeSession(fakes.mappings())),
        cast(AsyncSession, fakes.FakeSession(fakes.mappings())),
        request or _req(),
    )


def _is_marked_stale(request) -> bool:
    return getattr(request.state, "user_info_stale", False)


def _use_background_sessions(monkeypatch):
    """Give background refreshes fake sessions instead of real databases."""

    @asynccontextmanager
    async def fake_sessions():
        yield fakes.FakeSession(fakes.mappings()), fakes.FakeSession(fakes.mappings())

    monkeypatch.setattr(sec, "_background_sessions", fake_sessions)


async def _finish_background_refreshes():
    await asyncio.gather(*sec._refresh_tasks)


async def test_stale_entry_is_served_while_refreshed_in_background(monkeypatch):
    clock = _use_clock(monkeypatch)
    _use_background_sessions(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}

    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    # Past the TTL, inside the stale window. TDEI now reports a new group, but
    # its answer is held until the stale entry has been returned.
    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)

    request = _req()
    stale = await _validate_with(monkeypatch, payload, request)
    assert stale.getProjectGroupIds() == []
    assert _is_marked_stale(request)  # so the proxy re-checks any refusal
    assert len(sec._refresh_tasks) == 1

    # A second request in the same burst neither waits nor starts another.
    again = await _validate_with(monkeypatch, payload)
    assert again is stale
    assert len(sec._refresh_tasks) == 1

    tdei.release.set()
    await _finish_background_refreshes()
    assert tdei.calls == 1

    request = _req()
    fresh = await _validate_with(monkeypatch, payload, request)
    assert fresh.getProjectGroupIds() == ["pg-1"]
    assert not _is_marked_stale(request)


async def test_api_v1_request_waits_for_fresh_permissions_after_the_ttl(monkeypatch):
    """Someone just added to a project group must see it on the workspace pages."""
    clock = _use_clock(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}
    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    # Inside the stale window, but not a proxied request.
    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1
    monkeypatch.setattr(
        sec, "_tdei_client", _FakeTdeiClient(_FakeResp(200, _pg_rows()))
    )
    request = _req("/api/v1/workspaces/mine")
    info = await _validate_with(monkeypatch, payload, request)

    assert info.getProjectGroupIds() == ["pg-1"]
    assert not _is_marked_stale(request)
    assert not sec._refresh_tasks


async def test_fetch_fresh_user_info_returns_fresh_permissions(monkeypatch):
    monkeypatch.setattr(
        sec,
        "validate_and_decode_token",
        AsyncMock(return_value={"sub": USER_ID, "jti": "j1"}),
    )
    monkeypatch.setattr(
        sec, "_tdei_client", _FakeTdeiClient(_FakeResp(200, _pg_rows()))
    )

    info = await sec.fetch_fresh_user_info(
        "tok",
        cast(AsyncSession, fakes.FakeSession(fakes.mappings())),
        cast(AsyncSession, fakes.FakeSession(fakes.mappings())),
    )

    assert info.getProjectGroupIds() == ["pg-1"]
    assert sec._user_info_cache[UUID(USER_ID)].info is info


async def test_a_fetch_uses_an_entry_fetched_within_the_ttl(monkeypatch):
    """E.g. a background refresh finished just before the proxy's re-check."""
    clock = _use_clock(monkeypatch)
    info = factories.make_user_info(user_id=USER_ID)
    info.token_jti = "j1"
    sec._user_info_cache[UUID(USER_ID)] = sec._CachedUser(info, clock[0] - 1)

    async def must_not_fetch():
        raise AssertionError("fetched although a fresh entry was cached")

    assert await sec._fetch_user_info_once(UUID(USER_ID), "j1", must_not_fetch) is info

    # Not for another token, or once the entry is past the TTL.
    fetched = factories.make_user_info(user_id=USER_ID)

    async def fetch():
        return fetched

    assert await sec._fetch_user_info_once(UUID(USER_ID), "j2", fetch) is fetched
    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS
    sec._user_info_cache[UUID(USER_ID)] = sec._CachedUser(info, clock[0] - 20)
    assert await sec._fetch_user_info_once(UUID(USER_ID), "j1", fetch) is fetched


async def test_fetch_fresh_user_info_joins_a_running_fetch(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    running = asyncio.create_task(_validate_with(monkeypatch, payload))
    await tdei.called.wait()
    joined = asyncio.create_task(
        sec.fetch_fresh_user_info(
            "tok",
            cast(AsyncSession, fakes.FakeSession()),
            cast(AsyncSession, fakes.FakeSession()),
        )
    )
    await asyncio.sleep(0)
    tdei.release.set()

    assert await joined is await running
    assert tdei.calls == 1


async def test_a_fresh_cache_hit_logs_at_debug_and_a_stale_hit_at_info(
    monkeypatch, caplog
):
    clock = _use_clock(monkeypatch)
    _use_background_sessions(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}
    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    def cache_hits():
        return [
            (r.levelno, r.getMessage())
            for r in caplog.records
            if "cache hit" in r.getMessage()
        ]

    with caplog.at_level(logging.DEBUG, logger="api.core.security"):
        await _validate_with(monkeypatch, payload)
        assert cache_hits() == [(logging.DEBUG, "Token validation cache hit")]

        caplog.clear()
        clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1
        await _validate_with(monkeypatch, payload)
        await _finish_background_refreshes()
        assert cache_hits() == [
            (logging.INFO, "Token validation cache hit (stale); refreshing")
        ]


async def test_entry_past_the_stale_window_waits_for_a_fetch(monkeypatch):
    clock = _use_clock(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}
    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    clock[0] += sec.settings.WS_USER_INFO_SERVE_STALE_SECONDS + 1
    monkeypatch.setattr(
        sec, "_tdei_client", _FakeTdeiClient(_FakeResp(200, _pg_rows()))
    )

    info = await _validate_with(monkeypatch, payload)
    assert info.getProjectGroupIds() == ["pg-1"]
    assert not sec._refresh_tasks


async def test_failed_background_refresh_drops_the_stale_entry(monkeypatch):
    clock = _use_clock(monkeypatch)
    _use_background_sessions(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}
    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    # TDEI now refuses the token (e.g. the session was revoked).
    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1
    monkeypatch.setattr(sec, "_tdei_client", _FakeTdeiClient(_FakeResp(401, None)))

    await _validate_with(monkeypatch, payload)  # stale entry, refresh started
    await _finish_background_refreshes()
    assert UUID(USER_ID) not in sec._user_info_cache

    # The next request fetches in the foreground and gets the refusal itself.
    with pytest.raises(HTTPException) as exc:
        await _validate_with(monkeypatch, payload)
    assert exc.value.status_code == 401


async def test_concurrent_misses_share_one_fetch(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    requests = [
        asyncio.create_task(_validate_with(monkeypatch, payload)) for _ in range(5)
    ]
    await tdei.called.wait()
    await asyncio.sleep(0)  # let the other four reach the shared fetch
    tdei.release.set()
    results = await asyncio.gather(*requests)

    assert tdei.calls == 1
    assert all(r is results[0] for r in results)
    assert results[0].getProjectGroupIds() == ["pg-1"]
    assert sec._user_info_cache[UUID(USER_ID)].info is results[0]
    assert not sec._inflight_fetches


async def test_concurrent_misses_share_the_fetch_failure(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(403, None))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    requests = [
        asyncio.create_task(_validate_with(monkeypatch, payload)) for _ in range(5)
    ]
    await tdei.called.wait()
    await asyncio.sleep(0)
    tdei.release.set()
    results = await asyncio.gather(*requests, return_exceptions=True)

    assert tdei.calls == 1
    assert all(isinstance(r, HTTPException) and r.status_code == 401 for r in results)
    assert UUID(USER_ID) not in sec._user_info_cache
    assert not sec._inflight_fetches


async def test_waiter_takes_over_when_the_fetching_request_is_cancelled(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    first = asyncio.create_task(_validate_with(monkeypatch, payload))
    await tdei.called.wait()
    waiter = asyncio.create_task(_validate_with(monkeypatch, payload))
    await asyncio.sleep(0)  # waiter is now awaiting the shared fetch

    first.cancel()  # the editor aborted that tile request
    with pytest.raises(asyncio.CancelledError):
        await first

    tdei.release.set()
    info = await waiter
    assert info.getProjectGroupIds() == ["pg-1"]
    assert tdei.calls == 2  # the waiter ran its own fetch


async def test_cancelling_a_waiter_leaves_the_shared_fetch_running(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    first = asyncio.create_task(_validate_with(monkeypatch, payload))
    await tdei.called.wait()
    waiter = asyncio.create_task(_validate_with(monkeypatch, payload))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    tdei.release.set()
    info = await first
    assert info.getProjectGroupIds() == ["pg-1"]
    assert tdei.calls == 1


async def test_eviction_during_a_fetch_keeps_its_result_out_of_the_cache(monkeypatch):
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    payload = {"sub": USER_ID, "jti": "j1"}

    request = asyncio.create_task(_validate_with(monkeypatch, payload))
    await tdei.called.wait()
    # A workspace role changes while that fetch is reading the old roles.
    sec.evict_user_from_cache(UUID(USER_ID))
    assert not sec._inflight_fetches

    tdei.release.set()
    await request  # the request itself still gets its answer
    assert UUID(USER_ID) not in sec._user_info_cache


async def test_close_tdei_client_cancels_background_refreshes(monkeypatch):
    clock = _use_clock(monkeypatch)
    _use_background_sessions(monkeypatch)
    payload = {"sub": USER_ID, "jti": "j1"}
    await _run_validate(
        monkeypatch,
        payload=payload,
        tdei=_FakeTdeiClient(_FakeResp(200, [])),
        task=fakes.FakeSession(fakes.mappings()),
        osm=fakes.FakeSession(fakes.mappings()),
    )

    clock[0] += sec.settings.WS_USER_INFO_CACHE_TTL_SECONDS + 1
    tdei = _GatedTdeiClient(_FakeResp(200, _pg_rows()))  # never released
    monkeypatch.setattr(sec, "_tdei_client", tdei)
    await _validate_with(monkeypatch, payload)
    await tdei.called.wait()
    refresh = next(iter(sec._refresh_tasks))

    await sec.close_tdei_client()

    assert refresh.cancelled()
    assert not sec._refresh_tasks
    assert sec._tdei_client is None


async def test_background_refresh_opens_its_own_sessions(monkeypatch):
    """Not the request's: those close when its response is sent."""
    events: list[tuple[str, object]] = []
    created: list[tuple[object, dict]] = []

    class RecordingSession:
        def __init__(self, bind, **kwargs):
            self.bind = bind
            created.append((bind, kwargs))

        async def __aenter__(self):
            events.append(("open", self.bind))
            return self

        async def __aexit__(self, *exc):
            events.append(("close", self.bind))

    monkeypatch.setattr(sec, "AsyncSession", RecordingSession)

    async with sec._background_sessions():
        pass
    assert created == [
        (sec.osm_engine, {"expire_on_commit": False}),
        (sec.task_engine, {"expire_on_commit": False}),
    ]
    assert events == [
        ("open", sec.osm_engine),
        ("open", sec.task_engine),
        ("close", sec.task_engine),
        ("close", sec.osm_engine),
    ]


def test_tdei_clients_keep_idle_connections_for_the_configured_time(monkeypatch):
    made: list[dict] = []

    class Recording(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            made.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(sec.httpx, "AsyncClient", Recording)
    monkeypatch.setattr(sec.settings, "WS_HTTP_KEEPALIVE_SECONDS", 42.0)
    monkeypatch.setattr(sec, "_tdei_client", None)
    monkeypatch.setattr(sec, "_tdei_api_client", None)

    sec.init_tdei_client()

    assert len(made) == 2
    assert all(kw["limits"].keepalive_expiry == 42.0 for kw in made)


# --- TDEIHTTPBearer: Bearer or Basic ---------------------------------------
#
# Third-party OSM editors commonly cannot set a custom Authorization scheme, so
# the TDEI token is also accepted over HTTP Basic: workspace id as the username,
# token as the password. Specified in the workspaces-stack nginx.conf, which is
# not deployed -- the deployed osm-web runs lighttpd and does no token mapping,
# so this layer owns it.
#
# A TDEI token is ~1.4KB. JOSM will not carry that in its username field: it
# stores the value truncated and echoes it back in its error dialogs. The
# workspace id is four digits, and the password field has no such trouble -- and
# a username that names the workspace means the editor can be pointed at the
# bare `/api` URL, which is the other thing JOSM cannot be made to vary.


def _request_with_auth(value: str | None, path: str = "/api/0.6/map"):
    """A minimal Starlette request carrying (or omitting) an Authorization header.

    Defaults to a proxied OSM path, where Basic is allowed. Pass an `/api/v1/`
    path to exercise the Bearer-only scoping.
    """
    raw = [] if value is None else [(b"authorization", value.encode())]
    return Request({"type": "http", "headers": raw, "method": "GET", "path": path})


def _basic(username: str, password: str = "") -> str:
    return "Basic " + b64encode(f"{username}:{password}".encode()).decode()


async def test_bearer_token_is_accepted():
    creds = await sec.security(_request_with_auth("Bearer abc.def.ghi"))
    assert creds is not None
    assert creds.credentials == "abc.def.ghi"


# Shape-valid but never decoded: these tests stop at the credential parsing.
_A_JWT = "head.payload.sig"


async def _creds_and_workspace(header: str, path: str = "/api/0.6/map"):
    """Return the credentials and the workspace id stashed on the request."""
    request = _request_with_auth(header, path=path)
    creds = await sec.security(request)
    return creds, getattr(request.state, "basic_workspace_id", None)


async def test_basic_password_is_the_token_and_username_is_the_workspace():
    creds, workspace_id = await _creds_and_workspace(_basic("2366", _A_JWT))
    assert creds is not None
    assert creds.credentials == _A_JWT
    # Normalized so everything downstream sees a single shape.
    assert creds.scheme == "Bearer"
    assert workspace_id == 2366


@pytest.mark.parametrize(
    "username",
    [
        "2366",
        "workspace2366",
        "workspace/2366",
        "workspace-2366",
        "workspace_2366",
        "WORKSPACE/2366",
    ],
)
async def test_workspace_id_username_spellings(username):
    """A field labelled "username" invites a word, so accept the obvious ones."""
    creds, workspace_id = await _creds_and_workspace(_basic(username, _A_JWT))
    assert creds is not None
    assert creds.credentials == _A_JWT
    assert workspace_id == 2366


async def test_bearer_leaves_no_basic_workspace_id_behind():
    """Only Basic names a workspace this way; Bearer must not appear to."""
    _, workspace_id = await _creds_and_workspace("Bearer abc.def.ghi")
    assert workspace_id is None


async def test_basic_with_a_token_in_the_username_says_where_it_moved():
    """The retired placement. It was deployed, so the 401 has to be specific.

    A caller who followed the old convention otherwise sees only that their
    known-good token stopped working.
    """
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("abc.def.ghi")))
    assert excinfo.value.status_code == 401
    assert "password" in excinfo.value.detail
    assert "not the username" in excinfo.value.detail


async def test_basic_with_a_token_in_the_username_is_refused_whatever_the_password():
    """Not a fallback: the old form cannot be revived by filling in a password."""
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("abc.def.ghi", _A_JWT)))
    assert excinfo.value.status_code == 401
    assert "not the username" in excinfo.value.detail


async def test_basic_with_a_username_that_is_not_a_workspace_id_is_rejected():
    """The classic mistake: account name typed into the username box."""
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("alice", _A_JWT)))
    assert excinfo.value.status_code == 401
    # Quotes the username back, so the caller can see what was read.
    assert "alice" in excinfo.value.detail
    assert "workspace id" in excinfo.value.detail


async def test_basic_with_empty_username_is_rejected():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("", _A_JWT)))
    assert excinfo.value.status_code == 401
    assert "no username" in excinfo.value.detail


async def test_basic_with_no_password_is_rejected():
    """A workspace id alone is a claim, not a credential."""
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("2366", "")))
    assert excinfo.value.status_code == 401
    assert "no password" in excinfo.value.detail


async def test_basic_with_undecodable_payload_is_rejected():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth("Basic !!!not-base64!!!"))
    assert excinfo.value.status_code == 401
    assert "base64" in excinfo.value.detail


async def test_a_non_jwt_password_is_not_second_guessed():
    """Only the username is validated here.

    Whatever is in the password is passed through and fails (or not) in the
    normal token validation, so this parsing never rejects on the token's
    shape.
    """
    creds, workspace_id = await _creds_and_workspace(_basic("2366", "not-a-jwt"))
    assert creds is not None
    assert creds.credentials == "not-a-jwt"
    assert workspace_id == 2366


@pytest.mark.parametrize(
    "header",
    [
        "Basic !!!not-base64!!!",
        _basic("", ""),
        _basic("", "the-token"),
        _basic("alice", "head.payload.sig"),
        _basic("abc.def.ghi"),
        _basic("2366", ""),
    ],
)
async def test_every_basic_rejection_explains_the_convention(header):
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(header))
    detail = excinfo.value.detail
    # Which field holds what is the whole of what a caller can get wrong.
    assert "workspace id" in detail
    assert "username" in detail
    assert "password" in detail


async def test_missing_authorization_header_is_rejected():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(None))
    assert excinfo.value.status_code == 401


async def test_unknown_scheme_is_rejected():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth("Digest deadbeef"))
    assert excinfo.value.status_code == 401


async def test_basic_auth_yields_a_fully_populated_user_info(monkeypatch):
    """Basic auth is not a second-class path for the native /api/v1 routes.

    `security` resolves the token *before* `validate_token` runs, so the JWT is
    decoded and the TDEI/DB lookups happen exactly as they do for a Bearer
    caller. Every authenticated route -- not just the OSM proxy -- therefore
    sees a fully populated UserInfo.
    """
    pg_id = "pg-1"
    payload = {"sub": USER_ID, "jti": "j1", "preferred_username": "alice"}
    decoded_tokens = []

    async def _decode(token):
        decoded_tokens.append(token)
        return payload

    monkeypatch.setattr(sec, "validate_and_decode_token", _decode)
    monkeypatch.setattr(
        sec,
        "_tdei_client",
        _FakeTdeiClient(
            _FakeResp(
                200,
                [
                    {
                        "tdei_project_group_id": pg_id,
                        "project_group_name": "PG One",
                        "roles": ["poc"],
                    }
                ],
            )
        ),
    )
    task = fakes.FakeSession(fakes.mappings({"tdeiProjectGroupId": pg_id, "id": 5}))
    osm = fakes.FakeSession(fakes.mappings({"workspace_id": 5, "role": "lead"}))

    creds = await sec.security(_request_with_auth(_basic("1", "the.jwt.here")))
    assert creds is not None
    info = await sec.validate_token(
        creds, cast(AsyncSession, osm), cast(AsyncSession, task), _req()
    )

    # The username field was what got JWT-decoded.
    assert decoded_tokens == ["the.jwt.here"]
    # ...and nothing about the resulting UserInfo is degraded.
    assert info.credentials == "the.jwt.here"
    assert info.user_uuid == UUID(USER_ID)
    assert info.user_name == "alice"
    assert info.getProjectGroupIds() == [pg_id]
    assert info.accessibleWorkspaceIds == {pg_id: [5]}
    assert info.osmWorkspaceRoles == {5: ["lead"]}
    assert info.isWorkspaceLead(5) is True


# --- Basic is scoped to the proxied OSM surface ----------------------------
#
# `validate_token` is one shared dependency, so accepting Basic anywhere would
# accept it everywhere -- including the Lead-gated /api/v1 admin endpoints.
# Scoped by path, which our routing decides, rather than by User-Agent, which
# the client chooses and can forge.


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/workspaces",
        "/api/v1/workspaces/1",
        "/api/v1/users/me",
    ],
)
async def test_basic_is_rejected_on_native_api_paths(path):
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(_basic("1", "a.valid.jwt"), path=path))
    assert excinfo.value.status_code == 401
    # Says why, rather than a bare "Not authenticated".
    assert "Basic" in excinfo.value.detail
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "path",
    [
        "/api/0.6/map",
        "/api/0.6/changeset/create",
        "/workspace/1/api/0.6/map",
        "/api/capabilities.json",
    ],
)
async def test_basic_is_accepted_on_proxied_osm_paths(path):
    creds = await sec.security(
        _request_with_auth(_basic("1", "a.valid.jwt"), path=path)
    )
    assert creds is not None
    assert creds.credentials == "a.valid.jwt"


# A client that only speaks Basic never sends credentials until it has been challenged, so the
# challenge has to name a scheme it can act on. JOSM reports "failed to initialize communication"
# against a Bearer challenge and never gets as far as sending its token.


async def test_missing_credentials_on_an_osm_path_challenge_basic():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(None, path="/api/0.6/map"))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"].startswith("Basic")


async def test_missing_credentials_on_a_prefixed_osm_path_challenge_basic():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(None, path="/workspace/7/api/0.6/map"))

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"].startswith("Basic")


async def test_missing_credentials_on_native_api_paths_still_challenge_bearer():
    # The /api/v1 surface does not accept Basic, so it must not invite it either.
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(_request_with_auth(None, path="/api/v1/workspaces"))

    assert excinfo.value.status_code in (401, 403)
    headers = excinfo.value.headers or {}
    assert not str(headers.get("WWW-Authenticate", "")).startswith("Basic")


async def test_unusable_basic_credentials_are_rechallenged_with_basic():
    with pytest.raises(HTTPException) as excinfo:
        await sec.security(
            _request_with_auth("Basic !!!not-base64!!!", path="/api/0.6/map")
        )

    assert excinfo.value.status_code == 401
    assert excinfo.value.headers is not None
    assert excinfo.value.headers["WWW-Authenticate"].startswith("Basic")


async def test_bearer_is_accepted_on_native_api_paths():
    # The scoping restricts Basic only; Bearer works everywhere as before.
    creds = await sec.security(
        _request_with_auth("Bearer a.valid.jwt", path="/api/v1/workspaces")
    )
    assert creds is not None
    assert creds.credentials == "a.valid.jwt"


# --- fetch_tdei_dataset ------------------------------------------------------

DATASET_ID = "33333333-3333-3333-3333-333333333333"


class _RecordingTdeiClient(_FakeTdeiClient):
    def __init__(self, resp=None, exc=None):
        super().__init__(resp, exc)
        self.calls: list[tuple[tuple, dict]] = []

    async def get(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return await super().get(*args, **kwargs)


async def test_fetch_tdei_dataset_returns_project_group_and_status(monkeypatch):
    tdei = _RecordingTdeiClient(
        _FakeResp(
            200,
            [
                {
                    "tdei_dataset_id": DATASET_ID,
                    "status": "Pre-Release",
                    "data_type": "osw",
                    "project_group": {"tdei_project_group_id": "pg-1", "name": "PG"},
                }
            ],
        )
    )
    monkeypatch.setattr(sec, "_tdei_api_client", tdei)

    dataset = await sec.fetch_tdei_dataset(DATASET_ID, "tok")

    assert dataset is not None
    assert dataset.project_group_id == "pg-1"
    assert dataset.status == "Pre-Release"
    assert dataset.data_type == "osw"
    assert dataset.is_released is False
    args, kwargs = tdei.calls[0]
    assert args == ("datasets",)
    # status=All, or TDEI would hide unreleased datasets.
    assert kwargs["params"] == {"tdei_dataset_id": DATASET_ID, "status": "All"}
    assert kwargs["headers"] == {"Authorization": "Bearer tok"}


async def test_fetch_tdei_dataset_publish_is_released(monkeypatch):
    monkeypatch.setattr(
        sec,
        "_tdei_api_client",
        _FakeTdeiClient(
            _FakeResp(
                200,
                [
                    {
                        "tdei_dataset_id": DATASET_ID,
                        "status": "Publish",
                        "project_group": {"tdei_project_group_id": "pg-1"},
                    }
                ],
            )
        ),
    )

    dataset = await sec.fetch_tdei_dataset(DATASET_ID, "tok")

    assert dataset is not None and dataset.is_released is True


@pytest.mark.parametrize(
    "dataset_id_from_tdei",
    [DATASET_ID.upper(), DATASET_ID.replace("-", ""), "{" + DATASET_ID + "}"],
)
async def test_fetch_tdei_dataset_matches_id_in_any_uuid_format(
    monkeypatch, dataset_id_from_tdei
):
    row = {"tdei_dataset_id": dataset_id_from_tdei, "status": "Publish"}
    monkeypatch.setattr(sec, "_tdei_api_client", _FakeTdeiClient(_FakeResp(200, [row])))

    dataset = await sec.fetch_tdei_dataset(DATASET_ID, "tok")

    assert dataset is not None and dataset.tdei_dataset_id == DATASET_ID


@pytest.mark.parametrize(
    "rows",
    [[], [{"tdei_dataset_id": "some-other-id", "status": "Publish"}], ["junk"]],
)
async def test_fetch_tdei_dataset_no_match_returns_none(monkeypatch, rows):
    monkeypatch.setattr(sec, "_tdei_api_client", _FakeTdeiClient(_FakeResp(200, rows)))

    assert await sec.fetch_tdei_dataset(DATASET_ID, "tok") is None


@pytest.mark.parametrize(
    "client, expected_status",
    [
        # validate_token already accepted the token: a TDEI 401 here is a
        # config mismatch, and must not look like an expired session.
        (_FakeTdeiClient(_FakeResp(401)), 502),
        (_FakeTdeiClient(_FakeResp(500)), 502),
        # A paginated wrapper or an error object sent with 200
        (_FakeTdeiClient(_FakeResp(200, {"items": []})), 502),
        (_FakeTdeiClient(_FakeResp(200, {"error": "x"})), 502),
        (_FakeTdeiClient(_FakeResp(200, raises=True)), 502),
        (_FakeTdeiClient(exc=httpx.ConnectError("x")), 502),
    ],
)
async def test_fetch_tdei_dataset_failures(monkeypatch, client, expected_status):
    monkeypatch.setattr(sec, "_tdei_api_client", client)

    with pytest.raises(HTTPException) as exc_info:
        await sec.fetch_tdei_dataset(DATASET_ID, "tok")
    assert exc_info.value.status_code == expected_status


# --- fetch_project_group_users ----------------------------------------------


async def test_fetch_project_group_users_names_members_from_first_and_last_name(
    monkeypatch,
):
    tdei = _FakeTdeiClient(
        _FakeResp(
            200,
            [
                {
                    "user_id": "u1",
                    "email": "alice@example.com",
                    "username": "alice@example.com",
                    "first_name": " Alice ",
                    "last_name": "Example",
                },
                {
                    "user_id": "u2",
                    "email": "bob@example.com",
                    "username": "bob@example.com",
                    "first_name": "",
                    "last_name": None,
                },
            ],
        )
    )
    monkeypatch.setattr(sec, "_tdei_client", tdei)

    members = await sec.fetch_project_group_users("pg-1", "tok")

    assert [(m.auth_uid, m.email, m.display_name) for m in members] == [
        ("u1", "alice@example.com", "Alice Example"),
        ("u2", "bob@example.com", None),
    ]
