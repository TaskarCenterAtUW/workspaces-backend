"""Schema tests for api/src/workspaces/schemas.py.

Covers the @test comments on the table models and WorkspaceResponse:
- table names / columns / PKs / FKs match the DB schema
- relationships are correctly defined
- enum TypeDecorators serialize to the DB and back without loss
- UUID / datetime values round-trip without precision loss
- WorkspaceResponse.from_workspace serializes for API responses incl. role
"""

from datetime import datetime
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy.engine.default import DefaultDialect

from api.src.users.schemas import WorkspaceUserRoleType
from api.src.workspaces.schemas import (
    MAX_OSM_IMPORT_BBOX_AREA_DEG2,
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

_SEATTLE_BBOX = [-122.3493, 47.61, -122.33, 47.6205]


def _from_osm(bbox):
    return WorkspaceCreateFromOSM(
        title="Downtown",
        tdeiProjectGroupId=UUID(factories.DEFAULT_PG_ID),
        bbox=bbox,
    )


def test_from_osm_accepts_a_valid_bbox():
    assert _from_osm(_SEATTLE_BBOX).bbox == _SEATTLE_BBOX


@pytest.mark.parametrize(
    "bbox",
    [
        [],
        [-122.35, 47.61, -122.33],  # 3 values
        [-122.35, 47.61, -122.33, 47.62, 0],  # 5 values
        ["west", 47.61, -122.33, 47.62],  # not a number
        [-181, 47.61, -122.33, 47.62],  # longitude out of range
        [-122.35, -91, -122.33, 47.62],  # latitude out of range
        [-122.35, 47.62, -122.33, 47.61],  # south >= north
        [-122.33, 47.61, -122.35, 47.62],  # west >= east
        [170, -10, -170, 10],  # crosses the antimeridian
        [-123, 47, -122, 48],  # 1 square degree: too large
    ],
)
def test_from_osm_rejects_a_bad_bbox(bbox):
    with pytest.raises(ValidationError):
        _from_osm(bbox)


def test_from_osm_bbox_limit_is_inclusive():
    side = MAX_OSM_IMPORT_BBOX_AREA_DEG2**0.5
    assert _from_osm([0, 0, side, side]).bbox == [0, 0, side, side]


def test_from_osm_workspace_is_osw_without_the_bbox_and_import_in_progress():
    workspace = _from_osm(_SEATTLE_BBOX).toWorkspaceCreate()

    assert workspace.type == WorkspaceType.OSW
    assert workspace.title == "Downtown"
    assert workspace.tdeiRecordId is None
    assert "bbox" not in workspace.model_dump()
    # WorkspaceRepository.create sets importStatus "in-progress" from this.
    assert workspace.isTDEIDataset()
