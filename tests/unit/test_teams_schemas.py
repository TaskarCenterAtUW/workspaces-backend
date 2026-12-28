"""Schema tests for api/src/teams/schemas.py.

Covers the @test comments on the table models:
- table name / columns match the DB schema
- foreign keys and relationships are correctly defined
- values serialize/deserialize without loss
"""

from uuid import UUID

import pytest
from pydantic import ValidationError

from api.src.teams.schemas import (
    WorkspaceTeam,
    WorkspaceTeamCreate,
    WorkspaceTeamItem,
    WorkspaceTeamJoin,
    WorkspaceTeamUpdate,
    WorkspaceTeamUser,
)
from tests.support import factories


def _table(model):
    # __table__ is added by SQLAlchemy at runtime; getattr keeps type-checkers happy.
    return getattr(model, "__table__")


def _fk_targets(model):
    return {fk.target_fullname for fk in _table(model).foreign_keys}


def test_team_user_link_table_schema():
    table = _table(WorkspaceTeamUser)
    assert table.name == "team_user"
    assert set(table.columns.keys()) == {"team_id", "user_id"}
    assert {c.name for c in table.primary_key.columns} == {"team_id", "user_id"}
    assert _fk_targets(WorkspaceTeamUser) == {"teams.id", "users.id"}


def test_team_table_schema():
    table = _table(WorkspaceTeam)
    assert table.name == "teams"
    assert {"id", "name", "workspace_id", "campaign_id", "campaign_code"} <= set(
        table.columns.keys()
    )
    assert table.columns["campaign_id"].nullable is True
    assert table.columns["campaign_code"].nullable is True
    assert [c.name for c in table.primary_key.columns] == ["id"]
    # workspace_id is indexed for lookups by workspace.
    assert table.columns["workspace_id"].index is True


def test_team_has_users_relationship():
    # The many-to-many to User goes through the team_user link model.
    rel = WorkspaceTeam.__sqlmodel_relationships__
    assert "users" in rel


def test_team_item_from_team_round_trip():
    user = factories.make_user(id=1)
    team = factories.make_team(id=7, name="Alpha", users=[user])

    item = WorkspaceTeamItem.from_team(team)

    assert item.id == 7
    assert item.name == "Alpha"
    assert item.member_count == 1
    # Serializes cleanly to a dict for API responses.
    assert item.model_dump() == {
        "id": 7,
        "name": "Alpha",
        "member_count": 1,
        "campaign": None,
    }


def test_team_create_requires_nonempty_name():
    assert WorkspaceTeamCreate(name="ok").name == "ok"
    with pytest.raises(ValidationError):
        WorkspaceTeamCreate(name="")


CAMPAIGN_ID = UUID("6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11")


def _team_with_campaign():
    return factories.make_team(
        id=7, name="Alpha", campaign_id=CAMPAIGN_ID, campaign_code="ABC123"
    )


def test_team_item_hides_campaign_by_default():
    assert WorkspaceTeamItem.from_team(_team_with_campaign()).campaign is None


def test_team_item_includes_campaign_when_asked():
    item = WorkspaceTeamItem.from_team(_team_with_campaign(), include_campaign=True)

    assert item.campaign is not None
    assert item.campaign.id == CAMPAIGN_ID
    assert item.campaign.code == "ABC123"


def test_team_item_without_campaign_is_null_even_when_asked():
    team = factories.make_team(id=7)
    assert WorkspaceTeamItem.from_team(team, include_campaign=True).campaign is None


@pytest.mark.parametrize("model", [WorkspaceTeamCreate, WorkspaceTeamUpdate])
def test_campaign_id_and_code_must_be_given_together(model):
    with pytest.raises(ValidationError):
        model(name="ok", campaignId=CAMPAIGN_ID)
    with pytest.raises(ValidationError):
        model(name="ok", campaignCode="ABC123")

    both = model(name="ok", campaignId=CAMPAIGN_ID, campaignCode="ABC123")
    assert both.campaignId == CAMPAIGN_ID
    assert both.campaignCode == "ABC123"


@pytest.mark.parametrize("model", [WorkspaceTeamCreate, WorkspaceTeamUpdate])
def test_blank_campaign_code_is_rejected(model):
    with pytest.raises(ValidationError):
        model(name="ok", campaignId=CAMPAIGN_ID, campaignCode="")


def test_update_reports_whether_campaign_was_sent():
    assert WorkspaceTeamUpdate(name="ok").campaign_fields_set is False

    cleared = WorkspaceTeamUpdate.model_validate(
        {"name": "ok", "campaignId": None, "campaignCode": None}
    )
    assert cleared.campaign_fields_set is True
    assert cleared.campaignId is None


def test_join_requires_nonblank_campaign_code():
    assert WorkspaceTeamJoin(campaignCode="ABC123").campaignCode == "ABC123"
    with pytest.raises(ValidationError):
        WorkspaceTeamJoin(campaignCode="")
