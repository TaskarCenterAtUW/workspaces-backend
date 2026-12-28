"""Integration tests for the OSM proxy (catch-all + capabilities) routes.

Covers the @test comments in api/main.py:
- STRIP_REQUEST_HEADERS are not forwarded upstream
- HOP_BY_HOP_HEADERS are not forwarded back to the client
- /api/capabilities.json is proxied without auth
- 4xx/5xx upstream responses are logged to Sentry and the status is preserved
- TENANTLESS_ENDPOINTS allow specific paths/methods without an X-Workspace
  header, but still authorize against the id in the path
- supplying a workspace never relaxes those path rules, and one that differs
  from the id in /api/0.6/workspaces/{id}... -> 400
- only the decorator's methods are proxied (others -> 405)
- X-Workspace not in the user's accessible workspaces -> 403
- a 403 decided on a stale user-info entry is re-checked on fresh permissions
- a workspace id in the HTTP Basic username selects the workspace
- missing X-Workspace and no bypass -> 400
- Host / X-Real-IP / X-Forwarded-* are set correctly upstream
- the response is streamed back unmodified with its status and headers
"""

from base64 import b64encode

import httpx
import pytest
from fastapi import Request

import api.main
from api.core.security import security, validate_token
from api.src.users.schemas import WorkspaceUserRoleType
from tests.support import factories, fakes
from tests.support.http import StreamingMockTransport


@pytest.fixture
def mock_osm(monkeypatch):
    """Default upstream returning 200 text/xml; records the forwarded request."""
    transport = StreamingMockTransport(
        lambda req: (200, {"content-type": "text/xml"}, b"<osm version='0.6'/>")
    )
    monkeypatch.setattr(
        api.main,
        "_osm_client",
        httpx.AsyncClient(transport=transport, base_url="http://osm-web"),
    )
    return transport


def install_osm(monkeypatch, handler):
    transport = StreamingMockTransport(handler)
    monkeypatch.setattr(
        api.main,
        "_osm_client",
        httpx.AsyncClient(transport=transport, base_url="http://osm-web"),
    )
    return transport


# --- capabilities ----------------------------------------------------------


async def test_capabilities_proxies_without_auth(client, mock_osm):
    response = await client.get("/api/capabilities.json")
    assert response.status_code == 200
    assert b"osm version" in response.content
    assert mock_osm.last_request.url.path == "/api/capabilities.json"


# OSM editors fetch capabilities before anything else and do so anonymously, under whatever server
# URL they are configured with -- which for this proxy includes the /workspace/{id}/ prefix.


@pytest.mark.parametrize(
    "path",
    [
        "/api/capabilities",
        "/api/capabilities.json",
        "/api/0.6/capabilities",
        "/workspace/7/api/capabilities",
        "/workspace/7/api/capabilities.json",
        "/workspace/7/api/0.6/capabilities",
    ],
)
async def test_capabilities_needs_no_auth_under_every_spelling(client, mock_osm, path):
    response = await client.get(path)

    assert response.status_code == 200
    # The workspace prefix is stripped before proxying; upstream only ever sees the OSM path.
    assert mock_osm.last_request.url.path == path.replace("/workspace/7", "")


# --- auth / tenant gating --------------------------------------------------


async def test_missing_workspace_header_without_bypass_returns_400(
    client, login, mock_osm
):
    login(factories.make_user_info())
    response = await client.get("/api/0.6/map")
    assert response.status_code == 400


async def test_workspace_header_without_access_returns_403(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})
    assert response.status_code == 403


@pytest.fixture
def login_stale(app):
    """Authenticate as `validate_token` does when it serves a stale cache entry."""

    def _login(user_info):
        async def _validate(request: Request):
            request.state.user_info_stale = True
            return user_info

        app.dependency_overrides[validate_token] = _validate
        return user_info

    return _login


@pytest.fixture
def fresh_permissions(monkeypatch):
    """Replace the fresh re-fetch with `user_info`; records the tokens it got."""
    calls: list[str] = []

    def _set(user_info):
        async def _fetch(token, _osm, _task):
            calls.append(token)
            return user_info

        monkeypatch.setattr(api.main, "fetch_fresh_user_info", _fetch)
        return calls

    return _set


async def test_stale_refusal_is_rechecked_on_fresh_permissions(
    client, login_stale, fresh_permissions, mock_osm
):
    """Added to the project group since the cached entry: proxied, not refused."""
    stale = login_stale(factories.make_user_info(accessible_workspace_ids={}))
    calls = fresh_permissions(
        factories.make_user_info(accessible_workspace_ids={"pg": [1]})
    )

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 200
    assert calls == [stale.credentials]
    assert mock_osm.last_request.headers["X-Workspace"] == "1"


async def test_stale_refusal_stands_when_fresh_permissions_refuse(
    client, login_stale, fresh_permissions, mock_osm
):
    login_stale(factories.make_user_info(accessible_workspace_ids={}))
    calls = fresh_permissions(factories.make_user_info(accessible_workspace_ids={}))

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 403
    assert len(calls) == 1
    assert mock_osm.last_request is None


async def test_refusal_on_a_fresh_entry_is_not_refetched(
    client, login, fresh_permissions, mock_osm
):
    login(factories.make_user_info(accessible_workspace_ids={}))
    calls = fresh_permissions(
        factories.make_user_info(accessible_workspace_ids={"pg": [1]})
    )

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 403
    assert calls == []


async def test_stale_entry_bad_request_is_not_refetched(
    client, login_stale, fresh_permissions, mock_osm
):
    login_stale(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    calls = fresh_permissions(factories.make_user_info())

    response = await client.get("/api/0.6/map")  # no workspace: 400, not 403

    assert response.status_code == 400
    assert calls == []


async def test_stale_tenantless_refusal_is_rechecked(
    client, login_stale, fresh_permissions, mock_osm
):
    """Made a lead (POC) since the cached entry: may now create the schema."""
    login_stale(factories.make_user_info(accessible_workspace_ids={}))
    calls = fresh_permissions(
        factories.make_user_info(
            project_group_ids=["pg"],
            poc_group_ids=("pg",),
            accessible_workspace_ids={"pg": [7]},
        )
    )

    response = await client.put("/api/0.6/workspaces/7")

    assert response.status_code == 200
    assert len(calls) == 1


async def test_non_integer_workspace_header_returns_400(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": "abc"})
    assert response.status_code == 400


async def test_contributor_request_is_proxied(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})
    assert response.status_code == 200
    assert b"osm version" in response.content


async def test_tenantless_workspace_put_allowed_for_lead_without_header(
    client, login, mock_osm
):
    # PUT /api/0.6/workspaces/{id} needs no X-Workspace (the schema is being
    # created, so there is nothing to SET search_path to) but still requires
    # lead on that id.
    login(
        factories.make_user_info(
            osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]}
        )
    )
    response = await client.put("/api/0.6/workspaces/123")
    assert response.status_code == 200
    assert mock_osm.last_request is not None


async def test_tenant_bypass_does_not_apply_to_wrong_method(client, login, mock_osm):
    # The bypass for /workspaces/{id} is PUT/DELETE only; GET still needs a header.
    login(factories.make_user_info())
    response = await client.get("/api/0.6/workspaces/123")
    assert response.status_code == 400


async def test_disallowed_method_returns_405(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    # TRACE is not in the @app.api_route methods list.
    response = await client.request(
        "TRACE", "/api/0.6/map", headers={"X-Workspace": "1"}
    )
    assert response.status_code == 405


# --- header handling -------------------------------------------------------


async def test_spoofed_request_headers_are_stripped(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    await client.get(
        "/api/0.6/map",
        headers={
            "X-Workspace": "1",
            "Host": "evil.example",
            "X-Forwarded-For": "9.9.9.9",
            "X-Real-IP": "9.9.9.9",
        },
    )

    fwd = mock_osm.last_request.headers
    # Host is rewritten to the upstream host, not the spoofed value.
    assert fwd["host"] == "osm-web"
    # X-Forwarded-* / X-Real-IP are set by the proxy, not passed through.
    assert fwd["x-forwarded-for"] != "9.9.9.9"
    assert fwd["x-real-ip"] != "9.9.9.9"
    assert "x-forwarded-proto" in fwd
    assert "x-forwarded-host" in fwd


async def test_hop_by_hop_response_headers_are_stripped(client, login, monkeypatch):
    install_osm(
        monkeypatch,
        lambda req: (
            200,
            {"content-type": "text/xml", "keep-alive": "timeout=5", "x-custom": "v"},
            b"<osm/>",
        ),
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 200
    # Non-hop-by-hop headers pass through; hop-by-hop ones are dropped.
    assert response.headers.get("x-custom") == "v"
    assert "keep-alive" not in response.headers


async def test_upstream_cors_headers_are_stripped(client, login, monkeypatch):
    # osm-rails sets its own Access-Control-*/Vary on some responses; forwarding
    # them would duplicate/conflict with CORSMiddleware's own headers.
    install_osm(
        monkeypatch,
        lambda req: (
            200,
            {
                "content-type": "application/xml",
                "access-control-allow-origin": "*",
                "vary": "Origin",
            },
            b"<osm/>",
        ),
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get("/api/0.6/users", headers={"X-Workspace": "1"})

    assert response.status_code == 200
    assert "vary" not in response.headers
    # Only CORSMiddleware's Access-Control-Allow-Origin should be present.
    assert response.headers.get("access-control-allow-origin") != "*"


# --- upstream status + body fidelity ---------------------------------------


async def test_upstream_error_is_logged_and_status_preserved(
    client, login, monkeypatch
):
    install_osm(monkeypatch, lambda req: (503, {"content-type": "text/plain"}, b"down"))
    captured = []
    monkeypatch.setattr(
        api.main.sentry_sdk, "capture_message", lambda msg: captured.append(msg)
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 503
    assert captured, "expected a Sentry capture_message for the 5xx upstream response"
    assert "503" in captured[0]


async def test_response_body_is_streamed_unmodified(client, login, monkeypatch):
    body = b"<osm>\n  <node id='1'/>\n</osm>"
    install_osm(
        monkeypatch, lambda req: (200, {"content-type": "application/xml"}, body)
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 200
    assert response.content == body
    assert response.headers["content-type"] == "application/xml"


async def test_proxied_response_is_not_recompressed(client, login, monkeypatch):
    # NativeApiGZipMiddleware covers /api/v1/ only; the proxy streams the
    # upstream's bytes through as received, even large ones.
    body = b"<osm>" + b"<node id='1'/>" * 200 + b"</osm>"
    install_osm(
        monkeypatch, lambda req: (200, {"content-type": "application/xml"}, body)
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get(
        "/api/0.6/map", headers={"X-Workspace": "1", "Accept-Encoding": "gzip"}
    )

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.content == body


# --- /workspace/{id}/ path prefix ------------------------------------------
#
# Workspace selection for third-party clients that cannot set an X-Workspace
# header. The prefix must be stripped before proxying: osm-web (lighttpd)
# anchors its cgimap dispatch rules at ^/api/0\.6/, so a prefixed path would
# match none of them and be misrouted to osm-rails. See docs/deploy/lighttpd.conf.


async def test_path_prefix_selects_workspace_without_header(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/workspace/1/api/0.6/map")
    assert response.status_code == 200
    # Prefix stripped upstream, and the workspace re-emitted as a header.
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == "/api/0.6/map"
    assert mock_osm.last_request.headers["X-Workspace"] == "1"


async def test_path_prefix_preserves_query_string(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/workspace/1/api/0.6/map?bbox=1,2,3,4")
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == "/api/0.6/map"
    assert mock_osm.last_request.url.query == b"bbox=1,2,3,4"


async def test_path_prefix_without_access_returns_403(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={}))
    response = await client.get("/workspace/1/api/0.6/map")
    assert response.status_code == 403


async def test_path_prefix_matching_header_is_accepted(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/workspace/1/api/0.6/map", headers={"X-Workspace": "1"}
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    # Exactly one X-Workspace upstream, not a duplicated pair.
    assert mock_osm.last_request.headers.get_list("X-Workspace") == ["1"]


async def test_path_prefix_conflicting_with_header_returns_400(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1, 2]}))
    response = await client.get(
        "/workspace/1/api/0.6/map", headers={"X-Workspace": "2"}
    )
    assert response.status_code == 400
    assert "mismatch" in response.json()["detail"].lower()
    # Refused before proxying — nothing reached the upstream.
    assert mock_osm.last_request is None


async def test_client_supplied_workspace_header_is_replaced_upstream(
    client, login, mock_osm
):
    # The forwarded header comes from the resolved id, not the raw client copy.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [7]}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": "007"})
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.headers.get_list("X-Workspace") == ["7"]


async def test_no_workspace_header_sent_upstream_for_tenantless_paths(
    client, login, mock_osm
):
    # Tenantless paths carry no workspace, so none should be invented.
    login(
        factories.make_user_info(
            osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]}
        )
    )
    response = await client.put("/api/0.6/workspaces/123")
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert "X-Workspace" not in mock_osm.last_request.headers


async def test_bare_workspace_prefix_is_not_treated_as_selection(
    client, login, mock_osm
):
    # `/workspace/123` with no trailing path is not a prefix (matches nginx's
    # `^/workspace/(\d+)/`), so it still needs a header -> 400.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    response = await client.get("/workspace/123")
    assert response.status_code == 400


async def test_path_prefix_is_stripped_before_api_v1_guard(client, login, mock_osm):
    # After stripping, this is an unrouted /api/v1 path -> clean 404, not a proxy.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/workspace/1/api/v1/does-not-exist")
    assert response.status_code == 404
    assert mock_osm.last_request is None


async def test_path_prefix_is_stripped_before_changeset_create_detection(
    client, login, mock_osm, task_session
):
    """A prefixed changeset/create still gets the review_requested tag.

    Detection runs on the stripped path, so the prefix does not hide a
    changeset creation from the auto-flag logic.
    """
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    task_session.queue(fakes.rows(factories.make_workspace(id=1, autoFlagReview=True)))

    response = await client.put(
        "/workspace/1/api/0.6/changeset/create",
        content=b"<osm><changeset/></osm>",
        headers={"content-type": "text/xml"},
    )

    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == "/api/0.6/changeset/create"
    assert b'k="review_requested"' in mock_osm.last_request.content


async def test_authorization_sent_upstream_is_always_bearer(client, login, mock_osm):
    """osm-rails/doorkeeper has no Basic path, so the proxy must normalize.

    The token comes from the validated `UserInfo`, so a caller who
    authenticated with Basic still reaches osm-rails as Bearer.
    """
    user = factories.make_user_info(accessible_workspace_ids={"pg": [1]})
    user.credentials = "jwt-from-basic-auth"
    login(user)

    response = await client.get(
        "/api/0.6/map",
        # A client-supplied Basic header must not survive to the upstream.
        headers={"X-Workspace": "1", "Authorization": "Basic aWdub3JlZDo="},
    )

    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.headers.get_list("Authorization") == [
        "Bearer jwt-from-basic-auth"
    ]


@pytest.mark.parametrize("value", ["", "   "])
async def test_empty_workspace_header_returns_400(client, login, mock_osm, value):
    """An empty value is malformed, not "a workspace you cannot reach".

    It previously fell back to "-1", which no user can access, so a blank
    header surfaced as a misleading 403 instead of the documented 400.
    """
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": value})
    assert response.status_code == 400
    assert "valid integer" in response.json()["detail"]
    assert mock_osm.last_request is None


async def test_valid_workspace_header_still_proxies(client, login, mock_osm):
    # Guard the "preserve existing handling for valid IDs" half of the change.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.headers["X-Workspace"] == "1"


# --- capabilities: unauthenticated, but relays nothing it did not validate ---


@pytest.mark.parametrize(
    "path,expected_upstream",
    [
        ("/api/capabilities", "/api/capabilities"),
        ("/api/capabilities.json", "/api/capabilities.json"),
        ("/api/0.6/capabilities", "/api/0.6/capabilities"),
        ("/workspace/7/api/capabilities", "/api/capabilities"),
        ("/workspace/7/api/capabilities.json", "/api/capabilities.json"),
        ("/workspace/7/api/0.6/capabilities", "/api/0.6/capabilities"),
    ],
)
async def test_capabilities_spellings_proxy_unauthenticated(
    client, mock_osm, path, expected_upstream
):
    # No login(): these routes are declared above the catch-all and never reach
    # validate_token, because OSM editors fetch capabilities before authenticating.
    response = await client.get(path)
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == expected_upstream


@pytest.mark.parametrize("bad", ["-1", "-99"])
async def test_capabilities_rejects_negative_workspace_id(client, mock_osm, bad):
    """The route's `int` accepts negatives; the strip regex (\\d+) does not.

    Previously the prefix survived and a malformed path was proxied, which came
    back 500 from an endpoint anyone can reach.
    """
    response = await client.get(f"/workspace/{bad}/api/capabilities")
    assert response.status_code == 422
    assert mock_osm.last_request is None


async def test_capabilities_does_not_relay_client_credentials(client, mock_osm):
    # Unauthenticated route: it validates no token and no workspace, so it must
    # forward neither rather than passing them upstream unchecked.
    response = await client.get(
        "/api/capabilities.json",
        headers={"Authorization": "Bearer not-validated", "X-Workspace": "99"},
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert "Authorization" not in mock_osm.last_request.headers
    assert "X-Workspace" not in mock_osm.last_request.headers


# --- tenantless endpoints authorize against the id in the path --------------
#
# These carry no tenant schema, so they cannot require an X-Workspace header.
# That is NOT the same as requiring nothing: rails has authorization explicitly
# disabled on both targets (`WorkspacesController` comments out
# `before_action :authorize` and calls `skip_authorization_check`;
# `UsersController` sets `skip_authorization_check :only => [:provision]`), so
# this proxy is the only thing standing in front of them.


@pytest.mark.parametrize("method", ["put", "delete"])
async def test_workspace_schema_management_requires_lead(
    client, login, mock_osm, method
):
    """PUT creates the OSM schema, DELETE drops it. Both are lead-only.

    Without this, any authenticated TDEI user could call
    `DELETE /api/0.6/workspaces/{id}` and have rails run
    `Apartment::Tenant.drop("workspace-{id}")` on any workspace.
    """
    # A contributor on the workspace, but not a lead.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))

    response = await getattr(client, method)("/api/0.6/workspaces/123")

    assert response.status_code == 403
    assert "lead" in response.json()["detail"].lower()
    assert mock_osm.last_request is None, "must not reach the OSM service"


@pytest.mark.parametrize("method", ["put", "delete"])
async def test_workspace_schema_management_checks_the_id_in_the_path(
    client, login, mock_osm, method
):
    # Lead on 1 confers nothing on 999 -- the id authorized is the one in the path.
    login(
        factories.make_user_info(osm_workspace_roles={1: [WorkspaceUserRoleType.LEAD]})
    )

    response = await getattr(client, method)("/api/0.6/workspaces/999")

    assert response.status_code == 403
    assert mock_osm.last_request is None


def _select_workspace(source: str, workspace_id: int, path: str):
    """(path, headers) selecting a workspace by header or by path prefix."""
    if source == "header":
        return path, {"X-Workspace": str(workspace_id)}
    return f"/workspace/{workspace_id}{path}", {}


@pytest.mark.parametrize("source", ["header", "prefix"])
@pytest.mark.parametrize(
    "method, path",
    [
        ("PUT", "/api/0.6/workspaces/999"),
        ("DELETE", "/api/0.6/workspaces/999"),
        ("DELETE", "/api/0.6/workspaces/999/"),
        ("GET", "/api/0.6/workspaces/999/bbox"),
        ("GET", "/api/0.6/workspaces/999/bbox.json"),
        # A matrix (`;`) param must not hide the real id from the match.
        ("DELETE", "/api/0.6/workspaces/999;x=1"),
    ],
)
async def test_supplied_workspace_must_match_the_id_in_the_path(
    client, login, mock_osm, source, method, path
):
    # Lead on 123, so only the mismatch can be what refuses this.
    login(
        factories.make_user_info(
            accessible_workspace_ids={"pg": [123]},
            osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]},
        )
    )
    url, headers = _select_workspace(source, 123, path)

    response = await client.request(method, url, headers=headers)

    assert response.status_code == 400
    assert "mismatch" in response.json()["detail"].lower()
    assert mock_osm.last_request is None


async def test_basic_username_workspace_must_match_the_id_in_the_path(
    app, client, mock_osm
):
    user = factories.make_user_info(accessible_workspace_ids={"pg": [123]})

    async def _basic_user(request: Request):
        request.state.basic_workspace_id = 123
        return user

    app.dependency_overrides[validate_token] = _basic_user

    response = await client.delete("/api/0.6/workspaces/999")

    assert response.status_code == 400
    assert mock_osm.last_request is None


@pytest.mark.parametrize("source", ["header", "prefix"])
@pytest.mark.parametrize(
    "method, path",
    [
        ("PUT", "/api/0.6/workspaces/123"),
        ("DELETE", "/api/0.6/workspaces/123"),
        # Other spellings that lighttpd and rails resolve to the same route.
        ("DELETE", "/api/0.6/workspaces/123/"),
        ("DELETE", "/api/0.6/workspaces/123.json"),
        ("DELETE", "/api/0.6/workspaces/123%20"),
        ("DELETE", "/api/0.6/workspaces/%253123"),
        ("DELETE", "/api/0.6/workspaces//123"),
        ("DELETE", "/api/0.6/x/%2E%2E/workspaces/123"),
        # Rack discards matrix (`;`) params before routing, so these reach
        # `workspaces#destroy` with id 123 too.
        ("DELETE", "/api/0.6/workspaces/123;foo=bar"),
        ("DELETE", "/api/0.6/workspaces/123;foo=bar.json"),
        # Rack::MethodOverride can turn this into a DELETE.
        ("POST", "/api/0.6/workspaces/123"),
    ],
)
async def test_supplied_workspace_does_not_bypass_the_lead_check(
    client, login, mock_osm, source, method, path
):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    url, headers = _select_workspace(source, 123, path)

    response = await client.request(method, url, headers=headers)

    assert response.status_code == 403
    assert "lead" in response.json()["detail"].lower()
    assert mock_osm.last_request is None


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_lead_may_manage_workspace_schema_with_matching_header(
    client, login, mock_osm, method
):
    login(
        factories.make_user_info(
            accessible_workspace_ids={"pg": [123]},
            osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]},
        )
    )
    response = await client.request(
        method, "/api/0.6/workspaces/123", headers={"X-Workspace": "123"}
    )
    assert response.status_code == 200


async def test_contributor_may_read_bbox_with_matching_header(client, login, mock_osm):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    response = await client.get(
        "/api/0.6/workspaces/123/bbox", headers={"X-Workspace": "123"}
    )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "sent, forwarded",
    [
        # Matrix param, dot segment and duplicate slash are resolved away before
        # proxying -- the same normalization the authorization check saw, so the
        # bytes rails routes cannot differ from the bytes that were authorized.
        ("/api/0.6/workspaces/123;x=1", "/api/0.6/workspaces/123"),
        ("/api/0.6/x/%2E%2E/workspaces/123", "/api/0.6/workspaces/123"),
        ("/api/0.6/workspaces//123", "/api/0.6/workspaces/123"),
    ],
)
async def test_authorized_request_is_proxied_on_the_normalized_path(
    client, login, mock_osm, sent, forwarded
):
    # Lead on 123, so the request is authorized and actually reaches upstream;
    # the assertion is on the path that got there.
    login(
        factories.make_user_info(
            accessible_workspace_ids={"pg": [123]},
            osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]},
        )
    )
    response = await client.delete(sent, headers={"X-Workspace": "123"})
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == forwarded


async def test_format_suffix_is_preserved_upstream(client, login, mock_osm):
    # Unlike the normalizations above, a `.format` suffix selects the response
    # representation, so it must survive to rails untouched.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    response = await client.get(
        "/api/0.6/workspaces/123/bbox.json", headers={"X-Workspace": "123"}
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.url.path == "/api/0.6/workspaces/123/bbox.json"


async def test_supplied_workspace_does_not_bypass_provisioning_self_check(
    client, login, mock_osm
):
    user = login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    headers = {"X-Workspace": "123"}

    for path in ("/api/0.6/user/someone-else", "/api/0.6/user/someone-else/"):
        response = await client.put(path, headers=headers)
        assert response.status_code == 403
        assert mock_osm.last_request is None

    ok = await client.put(f"/api/0.6/user/{user.user_uuid}", headers=headers)
    assert ok.status_code == 200


@pytest.mark.parametrize(
    "method, path",
    [
        ("PUT", "/api/0.6/user/preferences"),
        ("PUT", "/api/0.6/user/preferences.json"),
        ("POST", "/api/0.6/user/messages"),
    ],
)
async def test_user_resources_are_not_mistaken_for_provisioning(
    client, login, mock_osm, method, path
):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [123]}))
    response = await client.request(method, path, headers={"X-Workspace": "123"})
    assert response.status_code == 200


async def test_poc_may_manage_workspace_schema(client, login, mock_osm):
    # POC on the owning project group satisfies isWorkspaceLead.
    login(
        factories.make_user_info(
            project_group_ids=["pg"],
            accessible_workspace_ids={"pg": [123]},
            poc_group_ids=("pg",),
        )
    )
    response = await client.delete("/api/0.6/workspaces/123")
    assert response.status_code == 200


async def test_user_provisioning_is_limited_to_self(client, login, mock_osm):
    """`users#provision` upserts email/display_name for the given auth_uid.

    Unrestricted, any authenticated user could overwrite another user's OSM
    identity. The OSM auth_uid is the JWT sub, and the frontend only ever calls
    this with its own subject.
    """
    user = login(factories.make_user_info())

    ok = await client.put(f"/api/0.6/user/{user.user_uuid}")
    assert ok.status_code == 200

    mock_osm.last_request = None
    someone_else = await client.put(
        "/api/0.6/user/11111111-1111-1111-1111-111111111111"
    )
    assert someone_else.status_code == 403
    assert "your own" in someone_else.json()["detail"].lower()
    assert mock_osm.last_request is None


async def test_unmatched_tenantless_path_still_returns_400(client, login, mock_osm):
    # A path that matches no entry keeps the original "no header" error, rather
    # than falling into an authorization check it was never subject to.
    login(factories.make_user_info())
    response = await client.get("/api/0.6/map")
    assert response.status_code == 400
    assert "X-Workspace" in response.json()["detail"]


@pytest.mark.parametrize(
    "method, path",
    [
        # Alternate spellings rails routes to workspaces#destroy, sent with no
        # X-Workspace header. The tenantless branch must canonicalize these too,
        # or they slip past the lead check as an unmatched "no header" 400.
        ("DELETE", "/api/0.6/workspaces/999.json"),
        ("DELETE", "/api/0.6/workspaces/999/"),
        ("DELETE", "/api/0.6/workspaces/999;x=1"),
        ("DELETE", "/api/0.6/x/%2E%2E/workspaces/999"),
        # Rack::MethodOverride can turn a header-less POST into a DELETE.
        ("POST", "/api/0.6/workspaces/999"),
    ],
)
async def test_tenantless_schema_management_lead_check_survives_spellings(
    client, login, mock_osm, method, path
):
    # A contributor (not lead) on 999, and no X-Workspace header: the lead check
    # must still fire, on the canonical path, whatever the spelling or method.
    login(factories.make_user_info(accessible_workspace_ids={"pg": [999]}))

    response = await client.request(method, path)

    assert response.status_code == 403
    assert "lead" in response.json()["detail"].lower()
    assert mock_osm.last_request is None


async def test_tenantless_lead_may_manage_schema_via_post_override(
    client, login, mock_osm
):
    # The symmetric half: a header-less POST (method-overridden to DELETE) by a
    # lead is authorized and forwarded, not refused with a spurious 400.
    login(
        factories.make_user_info(
            accessible_workspace_ids={"pg": [999]},
            osm_workspace_roles={999: [WorkspaceUserRoleType.LEAD]},
        )
    )
    response = await client.post("/api/0.6/workspaces/999")
    assert response.status_code == 200
    assert mock_osm.last_request is not None


# --- Workspace id in the HTTP Basic username --------------------------------
#
# JOSM cannot hold a ~1.4KB TDEI token in its username field, and cannot be
# pointed at a URL carrying a `/workspace/{id}/` prefix either. So Basic is
# specified the one way: token in the password, workspace id in the username.
# `catch_all` reads the id off `request.state`, where `TDEIHTTPBearer` left it.


def _basic(username: str, password: str) -> str:
    return "Basic " + b64encode(f"{username}:{password}".encode()).decode()


# Shape-valid but never validated: `login_through_basic` supplies the principal.
_A_JWT = "head.payload.sig"


@pytest.fixture
def login_through_basic(app):
    """Authenticate with a fake principal, but through the real Basic parsing.

    `login` replaces `validate_token` outright, so credentials never reach
    `TDEIHTTPBearer` -- which is exactly where the workspace id in the Basic
    username is read. This keeps the fake user while still running the real
    scheme, so the id lands on `request.state` the way it does in production.
    """

    def _login(user_info=None):
        user_info = user_info or factories.make_user_info()

        async def _validate(request: Request):
            await security(request)
            return user_info

        app.dependency_overrides[validate_token] = _validate
        return user_info

    return _login


async def test_basic_username_workspace_selects_workspace(
    client, login_through_basic, mock_osm
):
    user = login_through_basic(
        factories.make_user_info(accessible_workspace_ids={"pg": [1]})
    )
    response = await client.get(
        "/api/0.6/map", headers={"Authorization": _basic("1", _A_JWT)}
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    # No prefix to strip, and the id re-emitted as the tenant header.
    assert mock_osm.last_request.url.path == "/api/0.6/map"
    assert mock_osm.last_request.headers["X-Workspace"] == "1"
    # Normalized to Bearer; the Basic header must not survive upstream.
    assert mock_osm.last_request.headers.get_list("Authorization") == [
        f"Bearer {user.credentials}"
    ]


async def test_basic_username_workspace_without_access_returns_403(
    client, login_through_basic, mock_osm
):
    login_through_basic(factories.make_user_info(accessible_workspace_ids={}))
    response = await client.get(
        "/api/0.6/map", headers={"Authorization": _basic("1", _A_JWT)}
    )
    assert response.status_code == 403
    assert mock_osm.last_request is None


async def test_basic_username_workspace_matching_prefix_is_accepted(
    client, login_through_basic, mock_osm
):
    login_through_basic(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/workspace/1/api/0.6/map", headers={"Authorization": _basic("1", _A_JWT)}
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.headers.get_list("X-Workspace") == ["1"]


async def test_basic_username_workspace_conflicting_with_prefix_returns_400(
    client, login_through_basic, mock_osm
):
    login_through_basic(
        factories.make_user_info(accessible_workspace_ids={"pg": [1, 2]})
    )
    response = await client.get(
        "/workspace/2/api/0.6/map", headers={"Authorization": _basic("1", _A_JWT)}
    )
    assert response.status_code == 400
    assert "mismatch" in response.json()["detail"].lower()
    # Refused before proxying, like the prefix/header conflict above.
    assert mock_osm.last_request is None


async def test_basic_username_workspace_conflicting_with_header_returns_400(
    client, login_through_basic, mock_osm
):
    login_through_basic(
        factories.make_user_info(accessible_workspace_ids={"pg": [1, 2]})
    )
    response = await client.get(
        "/api/0.6/map",
        headers={"Authorization": _basic("1", _A_JWT), "X-Workspace": "2"},
    )
    assert response.status_code == 400
    assert "mismatch" in response.json()["detail"].lower()
    assert mock_osm.last_request is None


async def test_basic_token_in_the_username_is_refused(
    client, login_through_basic, mock_osm
):
    """The retired placement, refused at the credentials rather than later.

    It used to authenticate and then fail further along with "No X-Workspace
    header supplied", which says nothing about what actually changed.
    """
    login_through_basic(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/api/0.6/map", headers={"Authorization": _basic(_A_JWT, "")}
    )
    assert response.status_code == 401
    assert "not the username" in response.json()["detail"]
    assert mock_osm.last_request is None


async def test_basic_token_in_the_username_is_refused_even_with_a_prefix(
    client, login_through_basic, mock_osm
):
    """Naming the workspace in the path does not revive the old placement."""
    login_through_basic(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/workspace/1/api/0.6/map", headers={"Authorization": _basic(_A_JWT, "")}
    )
    assert response.status_code == 401
    assert mock_osm.last_request is None


# --- Accept-Encoding forced to deflate upstream -----------------------------
#
# Mitigation for AB#4307: the gateway's FastCGI connection to cgimap loses data
# in flight, and the loss scales with bytes outstanding at close, so a 25MB
# uncompressed response truncated 6/6 times where the 1.4MB deflate one never
# did. Scoped to callers who can read deflate -- nobody gets a coding they did
# not ask for.


@pytest.mark.parametrize(
    "accept_encoding",
    ["deflate", "gzip, deflate, br", "*", "br;q=1.0, deflate;q=0.5", "DEFLATE"],
)
async def test_accept_encoding_replaced_with_deflate(
    client, login, mock_osm, accept_encoding
):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/api/0.6/map",
        headers={"X-Workspace": "1", "Accept-Encoding": accept_encoding},
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    # Exactly one, so the caller's own value cannot ride along beside it.
    assert mock_osm.last_request.headers.get_list("Accept-Encoding") == ["deflate"]


@pytest.mark.parametrize(
    "accept_encoding",
    ["identity", "gzip", "deflate;q=0", "gzip, deflate;q=0"],
)
async def test_accept_encoding_left_alone_when_deflate_unacceptable(
    client, login, mock_osm, accept_encoding
):
    """A caller that cannot read deflate keeps the bug rather than a broken body."""
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))
    response = await client.get(
        "/api/0.6/map",
        headers={"X-Workspace": "1", "Accept-Encoding": accept_encoding},
    )
    assert response.status_code == 200
    assert mock_osm.last_request is not None
    assert mock_osm.last_request.headers.get_list("Accept-Encoding") == [
        accept_encoding
    ]


# The absent-header case (RFC 9110 says it means "anything goes", but a caller
# that sends none usually cannot decode a coding, so it is refused) is covered in
# tests/unit/test_proxy_headers.py. It cannot be expressed here: httpx always
# sends an Accept-Encoding of its own, so a request carrying none never reaches
# the app through this client.


async def test_upstream_content_encoding_reaches_the_client(client, login, monkeypatch):
    """The response is proxied still-coded, so the header describing it has to
    survive -- strip it and the client gets bytes it cannot decode."""
    install_osm(
        monkeypatch,
        lambda req: (
            200,
            {"content-type": "text/xml", "content-encoding": "deflate"},
            b"\x78\x9c",
        ),
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get(
        "/api/0.6/map", headers={"X-Workspace": "1", "Accept-Encoding": "deflate"}
    )

    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "deflate"


# --- copies of this service's tables in a new workspace schema --------------


@pytest.fixture
def drop_calls(monkeypatch):
    """Records OSMRepository.dropServiceTableCopies calls instead of running them."""
    calls: list[int] = []

    async def record(self, workspace_id):
        calls.append(workspace_id)

    monkeypatch.setattr(
        api.main.OSMRepository, "dropServiceTableCopies", record, raising=True
    )
    return calls


def _lead_of_123():
    return factories.make_user_info(
        osm_workspace_roles={123: [WorkspaceUserRoleType.LEAD]}
    )


async def test_creating_a_workspace_schema_drops_the_table_copies(
    client, login, mock_osm, drop_calls
):
    login(_lead_of_123())

    response = await client.put("/api/0.6/workspaces/123")

    assert response.status_code == 200
    assert drop_calls == [123]


async def test_failed_schema_create_drops_nothing(
    client, login, monkeypatch, drop_calls
):
    login(_lead_of_123())
    install_osm(monkeypatch, lambda req: (500, {}, b"boom"))

    response = await client.put("/api/0.6/workspaces/123")

    assert response.status_code == 500
    assert drop_calls == []


async def test_deleting_a_workspace_schema_drops_nothing(
    client, login, mock_osm, drop_calls
):
    login(_lead_of_123())

    response = await client.delete("/api/0.6/workspaces/123")

    assert response.status_code == 200
    assert drop_calls == []


async def test_a_failed_drop_does_not_fail_the_create(
    client, login, mock_osm, monkeypatch
):
    async def fail(self, workspace_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(api.main.OSMRepository, "dropServiceTableCopies", fail)
    login(_lead_of_123())

    response = await client.put("/api/0.6/workspaces/123")

    assert response.status_code == 200


# --- Server-Timing ---------------------------------------------------------


def _timing_names(header):
    return [part.split(";")[0].strip() for part in header.split(",")]


async def test_proxied_response_reports_its_phases(client, login, mock_osm, caplog):
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    with caplog.at_level("INFO"):
        response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.status_code == 200
    # The mock transport emits no connection events, so no pool/connect phase.
    assert _timing_names(response.headers["server-timing"]) == [
        "deps",
        "app",
        "upstream",
        "total",
    ]
    (line,) = [
        r.getMessage() for r in caplog.records if "sent successfully" in r.getMessage()
    ]
    assert "(deps=" in line and "upstream=" in line and "total=" in line


async def test_server_timing_from_the_gateway_is_kept(client, login, monkeypatch):
    install_osm(
        monkeypatch,
        lambda req: (
            200,
            {"content-type": "text/xml", "Server-Timing": "cgimap;dur=12"},
            b"<osm/>",
        ),
    )
    login(factories.make_user_info(accessible_workspace_ids={"pg": [1]}))

    response = await client.get("/api/0.6/map", headers={"X-Workspace": "1"})

    assert response.headers["server-timing"].startswith("cgimap;dur=12, deps;dur=")
