"""Integration test: a stale user-info entry never refuses a proxied request.

Goes through the real ``validate_token`` and ``catch_all`` (no ``login``
fixture): the cached entry predates the user being added to a project group,
so it lacks the workspace. ``validate_token`` serves it as stale, ``catch_all``
would refuse on it, re-checks on fresh permissions, and proxies the request.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

import api.core.security as sec
import api.main
from tests.support import factories, fakes
from tests.support.http import StreamingMockTransport

USER_ID = "22222222-2222-2222-2222-222222222222"
WORKSPACE_ROW = {"tdeiProjectGroupId": "pg-1", "id": 1}


class _TdeiNowListsTheGroup:
    def __init__(self):
        self.calls = 0

    async def get(self, *args, **kwargs):
        self.calls += 1
        return httpx.Response(
            200,
            json=[
                {
                    "tdei_project_group_id": "pg-1",
                    "project_group_name": "PG",
                    "roles": ["member"],
                }
            ],
        )


@pytest.fixture(autouse=True)
async def _clean_cache():
    sec._user_info_cache.clear()
    sec._inflight_fetches.clear()
    yield
    await asyncio.gather(*sec._refresh_tasks, return_exceptions=True)
    sec._user_info_cache.clear()
    sec._inflight_fetches.clear()


async def test_user_added_to_a_group_is_proxied_despite_a_stale_entry(
    client, task_session, osm_session, monkeypatch
):
    clock = [1000.0]
    monkeypatch.setattr(sec, "_now", lambda: clock[0])
    monkeypatch.setattr(
        sec,
        "validate_and_decode_token",
        AsyncMock(return_value={"sub": USER_ID, "jti": "j1"}),
    )
    tdei = _TdeiNowListsTheGroup()
    monkeypatch.setattr(sec, "_tdei_client", tdei)

    # Cached 20 s ago, before the user was added: no access to workspace 1.
    cached = factories.make_user_info(user_id=USER_ID, accessible_workspace_ids={})
    cached.token_jti = "j1"
    sec._user_info_cache[UUID(USER_ID)] = sec._CachedUser(cached, clock[0] - 20)

    # The fresh fetch may run on the request's sessions or the background
    # refresh's, whichever starts first; both see the new membership.
    task_session.queue(fakes.mappings(WORKSPACE_ROW))

    @asynccontextmanager
    async def background_sessions():
        yield fakes.FakeSession(fakes.mappings()), fakes.FakeSession(
            fakes.mappings(WORKSPACE_ROW)
        )

    monkeypatch.setattr(sec, "_background_sessions", background_sessions)

    transport = StreamingMockTransport(
        lambda req: (200, {"content-type": "text/xml"}, b"<osm version='0.6'/>")
    )
    monkeypatch.setattr(
        api.main,
        "_osm_client",
        httpx.AsyncClient(transport=transport, base_url="http://osm-web"),
    )

    response = await client.get(
        "/api/0.6/map",
        headers={"Authorization": "Bearer tok", "X-Workspace": "1"},
    )

    assert response.status_code == 200
    assert transport.last_request is not None
    assert transport.last_request.headers["X-Workspace"] == "1"
    # The re-check and the background refresh shared one fetch, whichever ran it.
    assert tdei.calls == 1
