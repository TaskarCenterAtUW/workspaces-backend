"""Unit tests for the tasking task repository's geometry check and role resolution.

The task flows themselves run against PostGIS in
tests/integration/test_tasks_flow.py.
"""

from typing import cast
from uuid import uuid4

import pytest
from fastapi import HTTPException
from shapely.geometry import Polygon as ShapelyPolygon
from sqlmodel.ext.asyncio.session import AsyncSession

from api.src.tasking.tasks.repository import TaskingTaskRepository, _polygon_to_shapely
from tests.conftest import _make_user
from tests.support import fakes

WORKSPACE_ID = 7
PROJECT_ID = 3


def _square() -> dict:
    return {
        "type": "Polygon",
        "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
    }


def test_polygon_to_shapely_returns_a_valid_polygon():
    geom = _polygon_to_shapely(_square())

    assert isinstance(geom, ShapelyPolygon)
    assert geom.is_valid


@pytest.mark.parametrize(
    "geom, detail",
    [
        # Two points can't close a ring, so Shapely refuses to build it.
        (
            {"type": "Polygon", "coordinates": [[[0, 0], [1, 1]]]},
            "Invalid task geometry",
        ),
        ({"type": "Point", "coordinates": [0, 0]}, "must be a Polygon"),
        # A bow-tie crosses itself.
        (
            {
                "type": "Polygon",
                "coordinates": [[[0, 0], [1, 1], [1, 0], [0, 1], [0, 0]]],
            },
            "not valid",
        ),
    ],
    ids=["unparsable", "not-a-polygon", "self-intersecting"],
)
def test_polygon_to_shapely_rejects_bad_geometry_with_422(geom, detail):
    with pytest.raises(HTTPException) as excinfo:
        _polygon_to_shapely(geom)

    assert excinfo.value.status_code == 422
    assert detail in excinfo.value.detail


async def _role(workspace_role: str | None, project_role: str | None) -> str | None:
    """The effective role of a user with this workspace role and, if given,
    an explicit tasking_project_roles row."""
    user = _make_user(role=workspace_role, workspace_id=WORKSPACE_ID, pg_id=uuid4())
    session = fakes.FakeSession(
        fakes.rows(project_role) if project_role else fakes.empty()
    )
    repo = TaskingTaskRepository(cast(AsyncSession, session))
    return await repo._project_role(PROJECT_ID, user, WORKSPACE_ID)


@pytest.mark.parametrize(
    "workspace_role, project_role, expected",
    [
        # A workspace lead is never demoted by a stale project role.
        ("lead", "contributor", "lead"),
        ("lead", None, "lead"),
        # Otherwise an explicit project role wins, up or down.
        ("contributor", "validator", "validator"),
        ("validator", "contributor", "contributor"),
        # Without one, the workspace role decides.
        ("validator", None, "validator"),
        ("contributor", None, "contributor"),
        (None, None, None),
    ],
)
async def test_project_role_precedence(workspace_role, project_role, expected):
    assert await _role(workspace_role, project_role) == expected
