"""Unit tests for the TDEI referral-code and project-group lookups in
api/core/security.py (``fetch_tdei_referral_code``,
``fetch_tdei_project_group_name``).

TDEI is replaced by an ``httpx.MockTransport`` on ``_tdei_client``, so the
real request building and response handling run.
"""

from datetime import datetime, timezone

import httpx
import pytest
from fastapi import HTTPException

import api.core.security as sec

PG_ID = "11111111-1111-1111-1111-111111111111"


def use_tdei(monkeypatch, handler):
    """Point ``_tdei_client`` at a mock transport; return the request log."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(record),
        base_url="https://tdei.test/api/v1/",
    )
    monkeypatch.setattr(sec, "_tdei_client", client)
    return seen


# === fetch_tdei_referral_code ==============================================


async def test_referral_code_returns_name_and_validity(monkeypatch):
    seen = use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(
            200,
            json={
                "name": "Team A onboarding",
                "type": 2,
                "code": "ABC123",
                "valid_from": "2026-12-01T00:00:00.000Z",
                "valid_to": "2026-12-31T23:59:59Z",
            },
        ),
    )

    code = await sec.fetch_tdei_referral_code("ABC123")

    assert code is not None
    assert code.code == "ABC123"
    assert code.name == "Team A onboarding"
    assert code.valid_from == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert code.valid_to == datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
    # Public endpoint: no token is sent.
    assert seen[0].url.path == "/api/v1/referral-codes/ABC123"
    assert "authorization" not in seen[0].headers


async def test_referral_code_naive_dates_are_utc(monkeypatch):
    use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(
            200,
            json={
                "name": "N",
                "code": "X",
                "valid_from": "2026-12-01",
                "valid_to": "2026-12-31T23:59:59",
            },
        ),
    )

    code = await sec.fetch_tdei_referral_code("X")

    assert code is not None
    assert code.valid_from == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert code.valid_to == datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


async def test_referral_code_without_end_date(monkeypatch):
    use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(
            200, json={"name": "Always on", "code": "X", "valid_to": None}
        ),
    )

    code = await sec.fetch_tdei_referral_code("X")

    assert code is not None
    assert code.valid_from is None
    assert code.valid_to is None


async def test_referral_code_410_is_none(monkeypatch):
    # TDEI answers 410 for unknown, expired and inactive codes alike.
    use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(410, text="Invalid/Expired referral code"),
    )
    assert await sec.fetch_tdei_referral_code("NOPE") is None


async def test_referral_code_is_url_encoded(monkeypatch):
    seen = use_tdei(monkeypatch, lambda _r: httpx.Response(410))

    await sec.fetch_tdei_referral_code("A B/1")

    assert seen[0].url.raw_path == b"/api/v1/referral-codes/A%20B%2F1"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(404),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=["not", "an", "object"]),
    ],
)
async def test_referral_code_unusable_answer_is_502(monkeypatch, response):
    use_tdei(monkeypatch, lambda _r: response)

    with pytest.raises(HTTPException) as excinfo:
        await sec.fetch_tdei_referral_code("ABC123")

    assert excinfo.value.status_code == 502


async def test_referral_code_unreachable_is_502(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    use_tdei(monkeypatch, down)

    with pytest.raises(HTTPException) as excinfo:
        await sec.fetch_tdei_referral_code("ABC123")

    assert excinfo.value.status_code == 502


# === fetch_tdei_project_group_name =========================================


async def test_project_group_name_returns_matching_name(monkeypatch):
    seen = use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(
            200,
            json=[
                {"tdei_project_group_id": "other", "name": "Other"},
                # A different case still matches.
                {"tdei_project_group_id": PG_ID.upper(), "name": "Seattle"},
            ],
        ),
    )

    assert await sec.fetch_tdei_project_group_name(PG_ID, "tok") == "Seattle"
    assert seen[0].url.params["tdei_project_group_id"] == PG_ID
    assert seen[0].headers["authorization"] == "Bearer tok"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json=[]),
        httpx.Response(200, json=[{"tdei_project_group_id": "other", "name": "X"}]),
        httpx.Response(403),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"not": "a list"}),
    ],
)
async def test_project_group_name_failures_are_none(monkeypatch, response):
    use_tdei(monkeypatch, lambda _r: response)
    assert await sec.fetch_tdei_project_group_name(PG_ID, "tok") is None


async def test_project_group_name_unreachable_is_none(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    use_tdei(monkeypatch, down)
    assert await sec.fetch_tdei_project_group_name(PG_ID, "tok") is None


# === apply_tdei_referral_code ==============================================


async def test_apply_posts_with_token(monkeypatch):
    seen = use_tdei(monkeypatch, lambda _r: httpx.Response(200, json=True))

    await sec.apply_tdei_referral_code("A B/1", "tok")

    assert seen[0].method == "POST"
    assert seen[0].url.raw_path == b"/api/v1/referral-codes/apply/A%20B%2F1"
    assert seen[0].headers["authorization"] == "Bearer tok"


async def test_apply_expired_is_403(monkeypatch):
    use_tdei(monkeypatch, lambda _r: httpx.Response(410))

    with pytest.raises(HTTPException) as excinfo:
        await sec.apply_tdei_referral_code("OLD", "tok")

    assert excinfo.value.status_code == 403


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(400),
        httpx.Response(500),
        httpx.Response(200, json=False),
        httpx.Response(200, text="not json"),
    ],
)
async def test_apply_unusable_answer_is_502(monkeypatch, response):
    use_tdei(monkeypatch, lambda _r: response)

    with pytest.raises(HTTPException) as excinfo:
        await sec.apply_tdei_referral_code("ABC123", "tok")

    assert excinfo.value.status_code == 502


async def test_apply_unreachable_is_502(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    use_tdei(monkeypatch, down)

    with pytest.raises(HTTPException) as excinfo:
        await sec.apply_tdei_referral_code("ABC123", "tok")

    assert excinfo.value.status_code == 502


# === fetch_tdei_pg_referral_code ===========================================


def pg_row(**over):
    row = {
        "id": "6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11",
        "code": "ABC123",
        "name": "Team A onboarding",
        "is_active": True,
        "valid_to": None,
        "project_group_id": PG_ID,
    }
    row.update(over)
    return row


async def test_pg_code_picks_exact_code_ignoring_case(monkeypatch):
    seen = use_tdei(
        monkeypatch,
        lambda _r: httpx.Response(
            200,
            json={
                "data": [
                    # The filter is a partial match; the longer code is skipped.
                    pg_row(id="other", code="ABC1234"),
                    pg_row(),
                ]
            },
        ),
    )

    found = await sec.fetch_tdei_pg_referral_code(PG_ID, "abc123", "tok")

    assert found is not None
    assert found.id == "6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11"
    assert found.code == "ABC123"
    assert found.is_usable is True
    assert seen[0].url.path == f"/api/v1/project-group/{PG_ID}/referral-codes"
    assert seen[0].url.params["code"] == "abc123"
    assert seen[0].headers["authorization"] == "Bearer tok"


async def test_pg_code_missing_is_none(monkeypatch):
    use_tdei(monkeypatch, lambda _r: httpx.Response(200, json={"data": []}))
    assert await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok") is None


async def test_pg_code_reads_further_pages(monkeypatch):
    # 50 partial matches fill page 1; the exact code is on page 2.
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["page_no"] == "1":
            rows = [pg_row(id=f"o{i}", code=f"ABC123{i}") for i in range(50)]
        else:
            rows = [pg_row()]
        return httpx.Response(200, json={"data": rows})

    seen = use_tdei(monkeypatch, handler)

    found = await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok")

    assert found is not None
    assert found.id == "6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11"
    assert [r.url.params["page_no"] for r in seen] == ["1", "2"]


async def test_pg_code_stops_at_an_empty_page(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["page_no"] == "1":
            rows = [pg_row(id=f"o{i}", code=f"ABC123{i}") for i in range(50)]
        else:
            rows = []
        return httpx.Response(200, json={"data": rows})

    seen = use_tdei(monkeypatch, handler)

    assert await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok") is None
    assert [r.url.params["page_no"] for r in seen] == ["1", "2"]


async def test_pg_code_reads_past_short_pages(monkeypatch):
    # TDEI capping page_size below 50 must not end the search early.
    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page_no"]
        if page == "1":
            rows = [pg_row(id=f"o{i}", code=f"ABC123{i}") for i in range(10)]
        elif page == "2":
            rows = [pg_row()]
        else:
            rows = []
        return httpx.Response(200, json={"data": rows})

    seen = use_tdei(monkeypatch, handler)

    found = await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok")

    assert found is not None
    assert [r.url.params["page_no"] for r in seen] == ["1", "2"]


@pytest.mark.parametrize(
    "row, usable",
    [
        (pg_row(is_active=False), False),
        (pg_row(valid_to="2020-01-01T00:00:00Z"), False),
        (pg_row(valid_to="2999-01-01T00:00:00Z"), True),
        # No offset: taken as UTC instead of failing to compare.
        (pg_row(valid_to="2020-01-01T00:00:00"), False),
        (pg_row(valid_to="2999-01-01"), True),
    ],
)
async def test_pg_code_usability(monkeypatch, row, usable):
    use_tdei(monkeypatch, lambda _r: httpx.Response(200, json={"data": [row]}))

    found = await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok")

    assert found is not None
    assert found.is_usable is usable


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403),
        httpx.Response(401),
        httpx.Response(500),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[pg_row()]),  # not wrapped in {"data": ...}
        httpx.Response(200, json={"data": "nope"}),
    ],
)
async def test_pg_code_unusable_answer_is_502(monkeypatch, response):
    use_tdei(monkeypatch, lambda _r: response)

    with pytest.raises(HTTPException) as excinfo:
        await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok")

    assert excinfo.value.status_code == 502


async def test_pg_code_unreachable_is_502(monkeypatch):
    def down(_r):
        raise httpx.ConnectError("down")

    use_tdei(monkeypatch, down)

    with pytest.raises(HTTPException) as excinfo:
        await sec.fetch_tdei_pg_referral_code(PG_ID, "ABC123", "tok")

    assert excinfo.value.status_code == 502


# === UserInfo.isProjectGroupPoc ============================================


def test_is_project_group_poc():
    from tests.support import factories

    poc = factories.make_user_info(project_group_ids=[PG_ID], poc_group_ids=(PG_ID,))
    member = factories.make_user_info(project_group_ids=[PG_ID])

    assert poc.isProjectGroupPoc(PG_ID) is True
    assert poc.isProjectGroupPoc(PG_ID.upper()) is True
    assert poc.isProjectGroupPoc("99999999-9999-9999-9999-999999999999") is False
    assert member.isProjectGroupPoc(PG_ID) is False
