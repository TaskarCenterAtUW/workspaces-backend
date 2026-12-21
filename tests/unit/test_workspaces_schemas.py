"""Schema tests for api/src/workspaces/schemas.py.

Covers the @test comments on the table models and WorkspaceResponse:
- table names / columns / PKs / FKs match the DB schema
- relationships are correctly defined
- enum TypeDecorators serialize to the DB and back without loss
- UUID / datetime values round-trip without precision loss
- WorkspaceResponse.from_workspace serializes for API responses incl. role
"""

import re
from datetime import datetime
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy.engine.default import DefaultDialect

from api.src.users.schemas import WorkspaceUserRoleType
from api.src.workspaces.schemas import (
    ExternalAppsDefinitionType,
    IntEnumType,
    QuestDefinitionType,
    QuestDefinitionTypeName,
    QuestSettingsPatch,
    StrEnumType,
    Workspace,
    WorkspaceCreateFromOSM,
    WorkspaceImagery,
    WorkspaceLongQuest,
    WorkspaceResponse,
    WorkspaceType,
    _describe_invalid_polygon,
)
from tests.support import factories

_DIALECT = DefaultDialect()


def _table(model):
    # __table__ is added by SQLAlchemy at runtime; getattr keeps type-checkers happy.
    return getattr(model, "__table__")


def _fk_targets(model):
    return {fk.target_fullname for fk in _table(model).foreign_keys}


# --- table schemas ---------------------------------------------------------


def test_workspace_table_schema():
    table = _table(Workspace)
    assert table.name == "workspaces"
    expected = {
        "id",
        "type",
        "title",
        "description",
        "tdeiProjectGroupId",
        "tdeiRecordId",
        "tdeiServiceId",
        "tdeiMetadata",
        "createdAt",
        "createdBy",
        "createdByName",
        "updatedAt",
        "geometry",
        "externalAppAccess",
        "kartaViewToken",
    }
    assert expected <= set(table.columns.keys())
    assert [c.name for c in table.primary_key.columns] == ["id"]


def test_workspace_relationships_defined():
    rels = Workspace.__sqlmodel_relationships__
    assert "longFormQuestDef" in rels
    assert "imageryListDef" in rels


def test_long_quest_table_schema():
    table = _table(WorkspaceLongQuest)
    assert table.name == "workspaces_long_quests"
    assert {"workspace_id", "type", "definition", "url", "modifiedAt"} <= set(
        table.columns.keys()
    )
    assert [c.name for c in table.primary_key.columns] == ["workspace_id"]
    assert _fk_targets(WorkspaceLongQuest) == {"workspaces.id"}


def test_imagery_table_schema():
    table = _table(WorkspaceImagery)
    assert table.name == "workspaces_imagery"
    assert {"workspace_id", "definition", "modifiedAt"} <= set(table.columns.keys())
    assert [c.name for c in table.primary_key.columns] == ["workspace_id"]
    assert _fk_targets(WorkspaceImagery) == {"workspaces.id"}


# --- enum TypeDecorator round-trips (Python <-> DB) ------------------------


def test_int_enum_type_round_trip():
    deco = IntEnumType(QuestDefinitionType)
    # bind: enum -> int
    assert deco.process_bind_param(QuestDefinitionType.JSON, _DIALECT) == 1
    # result: int -> enum
    assert deco.process_result_value(1, _DIALECT) == QuestDefinitionType.JSON
    # None passes through both directions
    assert deco.process_bind_param(None, _DIALECT) is None
    assert deco.process_result_value(None, _DIALECT) is None


def test_str_enum_type_round_trip():
    deco = StrEnumType(WorkspaceType)
    assert deco.process_bind_param(WorkspaceType.OSW, _DIALECT) == "osw"
    assert deco.process_result_value("osw", _DIALECT) == WorkspaceType.OSW
    assert deco.process_bind_param(None, _DIALECT) is None
    assert deco.process_result_value(None, _DIALECT) is None


def test_external_apps_enum_round_trip():
    deco = IntEnumType(ExternalAppsDefinitionType)
    assert deco.process_bind_param(ExternalAppsDefinitionType.PUBLIC, _DIALECT) == 1
    assert (
        deco.process_result_value(2, _DIALECT)
        == ExternalAppsDefinitionType.PROJECT_GROUP
    )


# --- value preservation ----------------------------------------------------


def test_workspace_preserves_uuid_and_datetime():
    pg = UUID("11111111-1111-1111-1111-111111111111")
    created = datetime(2026, 1, 2, 3, 4, 5)
    ws = Workspace(
        id=1,
        type=WorkspaceType.OSW,
        title="T",
        tdeiProjectGroupId=pg,
        createdBy=pg,
        createdByName="N",
        createdAt=created,
        updatedAt=created,
    )
    assert ws.tdeiProjectGroupId == pg
    assert ws.createdAt == created  # no truncation
    assert ws.type == WorkspaceType.OSW


# --- WorkspaceResponse serialization --------------------------------------


def test_workspace_response_includes_effective_role():
    user = factories.make_user_info(
        osm_workspace_roles={1: [WorkspaceUserRoleType.LEAD]}
    )
    ws = factories.make_workspace(id=1, title="Mappy")

    resp = WorkspaceResponse.from_workspace(ws, user)

    assert resp.id == 1
    assert resp.title == "Mappy"
    assert resp.role == WorkspaceUserRoleType.LEAD
    assert resp.type == WorkspaceType.OSW
    assert resp.updatedAt == ws.updatedAt
    assert resp.projectsCount == 0
    assert resp.membersCount == 0


def test_workspace_response_includes_counts():
    user = factories.make_user_info()
    ws = factories.make_workspace(id=3)

    resp = WorkspaceResponse.from_workspace(ws, user, projects_count=5, members_count=2)

    assert resp.projectsCount == 5
    assert resp.membersCount == 2


def test_workspace_response_updated_at_falls_back_to_created_at():
    # Rows written before the updatedAt column existed read back as None --
    # the response should report createdAt for those rather than null.
    user = factories.make_user_info()
    created = datetime(2026, 1, 2, 3, 4, 5)
    ws = factories.make_workspace(id=4, updatedAt=None, createdAt=created)

    resp = WorkspaceResponse.from_workspace(ws, user)

    assert resp.updatedAt == created


def test_workspace_response_passes_through_defs():
    user = factories.make_user_info()
    ws = factories.make_workspace(id=2)

    resp = WorkspaceResponse.from_workspace(
        ws, user, imagery_list_def=[{"a": 1}], long_form_quest_def={"q": 2}
    )

    assert resp.imageryListDef == [{"a": 1}]
    assert resp.longFormQuestDef == {"q": 2}
    assert resp.role == WorkspaceUserRoleType.CONTRIBUTOR


# --- QuestSettingsPatch validation ----------------------------------------


def test_quest_settings_json_requires_object_definition():
    ok = QuestSettingsPatch(type=QuestDefinitionTypeName.JSON, definition='{"a": 1}')
    assert ok.type == QuestDefinitionTypeName.JSON

    with pytest.raises(ValidationError):
        QuestSettingsPatch(type=QuestDefinitionTypeName.JSON, definition=None)
    with pytest.raises(ValidationError):
        QuestSettingsPatch(type=QuestDefinitionTypeName.JSON, definition="not-json")


def test_quest_settings_url_requires_url():
    ok = QuestSettingsPatch(type=QuestDefinitionTypeName.URL, url="https://x")
    assert ok.url == "https://x"
    with pytest.raises(ValidationError):
        QuestSettingsPatch(type=QuestDefinitionTypeName.URL, url=None)


def test_quest_settings_none_rejects_payload():
    assert QuestSettingsPatch(type=QuestDefinitionTypeName.NONE).type == (
        QuestDefinitionTypeName.NONE
    )
    with pytest.raises(ValidationError):
        QuestSettingsPatch(type=QuestDefinitionTypeName.NONE, definition='{"a":1}')


# --- WorkspaceCreateFromOSM -------------------------------------------------

# A triangle in downtown Seattle.
_SEATTLE_RING = [[-122.3493, 47.61], [-122.33, 47.61], [-122.34, 47.6205]]


def _polygon(*rings, kind="Polygon"):
    return {"type": kind, "coordinates": [list(r) + [r[0]] for r in rings]}


def _from_osm(polygon):
    return WorkspaceCreateFromOSM(
        title="Downtown",
        tdeiProjectGroupId=UUID(factories.DEFAULT_PG_ID),
        polygon=polygon,
    )


def test_from_osm_accepts_a_valid_polygon():
    polygon = _from_osm(_polygon(_SEATTLE_RING)).polygon
    assert polygon.type == "Polygon"
    assert polygon.coordinates == [_SEATTLE_RING + [_SEATTLE_RING[0]]]


def test_from_osm_drops_altitudes():
    ring = [[lon, lat, 12.5] for lon, lat in _SEATTLE_RING]
    polygon = _from_osm(_polygon(ring)).polygon
    assert polygon.coordinates == [_SEATTLE_RING + [_SEATTLE_RING[0]]]


@pytest.mark.parametrize(
    "polygon",
    [
        {"type": "Point", "coordinates": [-122.34, 47.61]},
        _polygon(_SEATTLE_RING, kind="LineString"),
        {
            "type": "MultiPolygon",
            "coordinates": [_polygon(_SEATTLE_RING)["coordinates"]],
        },
        {"coordinates": _polygon(_SEATTLE_RING)["coordinates"]},  # no type
        {"type": "Polygon", "coordinates": []},  # no ring
        _polygon(  # a hole
            [[-122.35, 47.61], [-122.33, 47.61], [-122.33, 47.62], [-122.35, 47.62]],
            [[-122.345, 47.612], [-122.335, 47.612], [-122.34, 47.618]],
        ),
        {
            "type": "Polygon",
            "coordinates": [_SEATTLE_RING + [[-122.35, 47.615]]],
        },  # not closed
        _polygon(_SEATTLE_RING[:2]),  # 3 positions
        _polygon([[-122.35, 47.61], ["west", 47.61], [-122.34, 47.62]]),  # not a number
        _polygon([[-122.35], [-122.33, 47.61], [-122.34, 47.62]]),  # 1-number position
        _polygon([["-122.35", "47.61"], [-122.33, 47.61], [-122.34, 47.62]]),  # strings
        _polygon([[True, 47.61], [-122.33, 47.61], [-122.34, 47.62]]),  # a boolean
        _polygon([[-181, 47.61], [-122.33, 47.61], [-122.34, 47.62]]),  # lon range
        _polygon([[-122.35, -91], [-122.33, 47.61], [-122.34, 47.62]]),  # lat range
        _polygon([[179.9, 0], [-179.9, 0], [-179.9, 0.001]]),  # antimeridian
        _polygon([[0, 0], [0.1, 0.1], [0.2, 0.2]]),  # no area
    ],
)
def test_from_osm_rejects_a_bad_polygon(polygon):
    with pytest.raises(ValidationError):
        _from_osm(polygon)


@pytest.mark.parametrize(
    "ring, where",
    [
        # A figure-eight whose halves are equal, so its signed area is 0.
        ([[0, 0], [1, 1], [1, 0], [0, 1]], "(0.5000000, 0.5000000)"),
        # A lopsided figure-eight, with a non-zero signed area.
        ([[0, 0], [2, 1], [2, 0], [0, 2]], "(1.3333333, 0.6666667)"),
        # A spike that doubles back along an edge.
        ([[0, 0], [1, 0], [1, 1], [1, 2], [1, 1], [0, 1]], "(1.0000000, 1.0000000)"),
    ],
)
def test_from_osm_rejects_a_self_intersecting_polygon(ring, where):
    with pytest.raises(
        ValidationError, match=re.escape(f"intersects itself at {where}")
    ):
        _from_osm(_polygon(ring))


def test_from_osm_flat_polygon_says_no_area_not_self_intersection():
    with pytest.raises(ValidationError, match="polygon has no area"):
        _from_osm(_polygon([[0, 0], [0.1, 0.1], [0.2, 0.2]]))


def test_from_osm_accepts_a_concave_polygon_and_a_repeated_point():
    # Concave (an L shape) and with a point repeated: both valid.
    ring = [[0, 0], [2, 0], [2, 1], [1, 1], [1, 1], [1, 2], [0, 2]]
    assert _from_osm(_polygon(ring)).polygon.coordinates == [ring + [ring[0]]]


@pytest.mark.parametrize(
    "reason, message",
    [
        (
            "Too few points in geometry component[0 0]",
            "polygon is not valid: Too few points in geometry component at "
            "(0.0000000, 0.0000000)",
        ),
        ("Something else", "polygon is not valid: Something else"),
    ],
)
def test_describe_invalid_polygon_other_reasons(reason, message):
    assert _describe_invalid_polygon(reason) == message


def test_from_osm_rejects_a_multipolygon_with_a_clear_message():
    with pytest.raises(ValidationError, match="MultiPolygon is not supported"):
        _from_osm({"type": "MultiPolygon", "coordinates": []})


def test_from_osm_has_no_area_limit():
    # Ten degrees square: far larger than any area Overpass would serve today.
    ring = [[-130, 40], [-120, 40], [-120, 50], [-130, 50]]
    assert _from_osm(_polygon(ring)).polygon.coordinates == [ring + [ring[0]]]


def test_from_osm_workspace_is_osw_without_the_polygon_and_import_in_progress():
    workspace = _from_osm(_polygon(_SEATTLE_RING)).toWorkspaceCreate()

    assert workspace.type == WorkspaceType.OSW
    assert workspace.title == "Downtown"
    assert workspace.tdeiRecordId is None
    assert "polygon" not in workspace.model_dump()
    # WorkspaceRepository.create sets importStatus "in-progress" from this.
    assert workspace.isTDEIDataset()
