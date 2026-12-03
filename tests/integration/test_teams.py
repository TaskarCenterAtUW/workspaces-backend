"""Integration tests for the /workspaces/{id}/teams routes.

Covers the @test comments in api/src/teams/routes.py across all eight
endpoints. Team routes touch both DBs: the access guard / workspace lookup
hits the task DB (``workspace_repo.getById``) and team/user operations hit
the OSM DB. Queue results on the matching fake session in call order.

Note on access errors: for endpoints with no explicit lead check, access is
enforced by ``getById``, which raises 404 (NotFound) when the workspace is
missing or inaccessible -- so "not a member" surfaces as 404, not 403, there.
"""

from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import HTTPException

import api.src.teams.routes as team_routes
from api.core.security import TdeiProjectGroupReferralCode, TdeiReferralCode
from api.src.users.schemas import WorkspaceUserRoleType
from tests.support import factories, fakes


def base(workspace_id=1):
    return f"/api/v1/workspaces/{workspace_id}/teams"


@pytest.fixture
def lead():
    return factories.make_user_info(
        osm_workspace_roles={1: [WorkspaceUserRoleType.LEAD]}
    )


@pytest.fixture
def poc():
    """A POC of the workspace's project group (and so also its lead)."""
    return factories.make_user_info(
        poc_group_ids=(factories.DEFAULT_PG_ID,),
        accessible_workspace_ids={factories.DEFAULT_PG_ID: [1]},
    )


@pytest.fixture
def pg_codes(monkeypatch):
    """Stub TDEI's list of the project group's codes; record the lookups."""
    state = {
        "found": TdeiProjectGroupReferralCode(
            id="6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11",
            code="ABC123",
            name="Team A onboarding",
            is_active=True,
            valid_to=None,
        ),
        "lookups": [],
    }

    async def fake_lookup(pg_id, code, token):
        state["lookups"].append((pg_id, code))
        return state["found"]

    monkeypatch.setattr(team_routes, "fetch_tdei_pg_referral_code", fake_lookup)
    return state


def member():
    # A non-lead user (default factory grants no lead/validator role).
    return factories.make_user_info()


def ws_ok(task_session):
    """Queue a successful workspace access guard on the task DB."""
    task_session.queue(fakes.rows(factories.make_workspace(id=1)))


# === GET "" list teams =====================================================


async def test_list_teams_returns_items(client, login, task_session, osm_session):
    login(member())
    ws_ok(task_session)
    osm_session.queue(
        fakes.rows(
            factories.make_team(id=1, name="Alpha", users=[factories.make_user()]),
            factories.make_team(id=2, name="Beta", users=[]),
        )
    )

    response = await client.get(base())

    assert response.status_code == 200
    body = response.json()
    assert body[0] == {"id": 1, "name": "Alpha", "member_count": 1, "campaign": None}
    assert body[1]["member_count"] == 0


CAMPAIGN_ID = UUID("6b1f2c1e-8a8e-4d55-9a57-2f1d2b9f0c11")
CAMPAIGN = {"campaignId": str(CAMPAIGN_ID), "campaignCode": "ABC123"}


def team_with_campaign(id=1):
    return factories.make_team(
        id=id, name="Alpha", campaign_id=CAMPAIGN_ID, campaign_code="ABC123"
    )


async def test_list_teams_shows_campaign_to_lead(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.rows(team_with_campaign()))

    response = await client.get(base())

    assert response.status_code == 200
    assert response.json()[0]["campaign"] == {
        "id": str(CAMPAIGN_ID),
        "code": "ABC123",
    }


async def test_list_teams_hides_campaign_from_member(
    client, login, task_session, osm_session
):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.rows(team_with_campaign()))

    response = await client.get(base())

    assert response.status_code == 200
    assert response.json()[0]["campaign"] is None


async def test_list_teams_inaccessible_workspace_404(client, login, task_session):
    login(member())
    task_session.queue(fakes.empty())  # getById guard -> NotFound
    response = await client.get(base(42))
    assert response.status_code == 404


async def test_list_teams_unexpected_error_500(
    error_client, login, task_session, osm_session
):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.raises(RuntimeError("boom")))
    response = await error_client.get(base())
    assert response.status_code == 500


# === POST "" create team ===================================================


async def test_create_team_requires_lead(client, login):
    login(factories.make_user_info())
    response = await client.post(base(), json={"name": "New"})
    assert response.status_code == 403


async def test_create_team_as_lead(client, login, lead, task_session, osm_session):
    login(lead)
    ws_ok(task_session)  # getById guard
    # create -> add + commit + refresh assigns the id
    response = await client.post(base(), json={"name": "New Team"})
    assert response.status_code == 201
    assert isinstance(response.json(), int)
    assert osm_session.commits == 1


async def test_create_team_with_campaign_stores_it(
    client, login, poc, task_session, osm_session, pg_codes
):
    login(poc)
    ws_ok(task_session)

    response = await client.post(
        base(),
        json={
            "name": "New Team",
            "campaignId": str(CAMPAIGN_ID),
            "campaignCode": "abc123",
        },
    )

    assert response.status_code == 201
    (team,) = osm_session.added
    assert team.campaign_id == CAMPAIGN_ID
    # Stored as TDEI spells it, not as typed.
    assert team.campaign_code == "ABC123"
    assert pg_codes["lookups"] == [(factories.DEFAULT_PG_ID, "abc123")]


async def test_create_team_campaign_needs_poc(
    client, login, lead, task_session, osm_session, pg_codes
):
    login(lead)  # a workspace lead, but not a POC of the project group
    ws_ok(task_session)

    response = await client.post(base(), json={"name": "New Team", **CAMPAIGN})

    assert response.status_code == 403
    assert osm_session.added == []
    assert pg_codes["lookups"] == []


async def test_create_team_without_campaign_still_open_to_leads(
    client, login, lead, task_session, osm_session, pg_codes
):
    login(lead)
    ws_ok(task_session)

    response = await client.post(base(), json={"name": "New Team"})

    assert response.status_code == 201
    assert pg_codes["lookups"] == []


@pytest.mark.parametrize(
    "found",
    [
        None,  # the project group has no such code
        TdeiProjectGroupReferralCode(  # same code, different id
            id="00000000-0000-0000-0000-000000000000",
            code="ABC123",
            name="x",
            is_active=True,
            valid_to=None,
        ),
        TdeiProjectGroupReferralCode(  # inactive
            id=str(CAMPAIGN_ID), code="ABC123", name="x", is_active=False, valid_to=None
        ),
        TdeiProjectGroupReferralCode(  # past its end date
            id=str(CAMPAIGN_ID),
            code="ABC123",
            name="x",
            is_active=True,
            valid_to=datetime(2020, 1, 1, tzinfo=timezone.utc),
        ),
    ],
    ids=["not-in-group", "id-mismatch", "inactive", "expired"],
)
async def test_create_team_rejects_unusable_campaign(
    client, login, poc, task_session, osm_session, pg_codes, found
):
    login(poc)
    ws_ok(task_session)
    pg_codes["found"] = found

    response = await client.post(base(), json={"name": "New Team", **CAMPAIGN})

    assert response.status_code == 422
    assert osm_session.added == []


async def test_create_team_rejects_half_a_campaign(client, login, lead):
    login(lead)
    response = await client.post(base(), json={"name": "New", "campaignCode": "ABC123"})
    assert response.status_code == 422


async def test_create_team_workspace_missing_404(client, login, lead, task_session):
    login(lead)
    task_session.queue(fakes.empty())
    response = await client.post(base(), json={"name": "New"})
    assert response.status_code == 404


async def test_create_team_rejects_blank_name(client, login, lead):
    login(lead)
    response = await client.post(base(), json={"name": ""})
    assert response.status_code == 422


# === GET "/{team_id}" get one team =========================================


async def test_get_team_returns_item(client, login, task_session, osm_session):
    login(member())
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(factories.make_team(id=3, name="Gamma", users=[])),  # get_item
    )

    response = await client.get(f"{base()}/3")

    assert response.status_code == 200
    assert response.json()["id"] == 3


async def test_get_team_shows_campaign_to_lead(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(True), fakes.rows(team_with_campaign(id=3)))

    response = await client.get(f"{base()}/3")

    assert response.status_code == 200
    assert response.json()["campaign"]["code"] == "ABC123"


async def test_get_team_hides_campaign_from_member(
    client, login, task_session, osm_session
):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(True), fakes.rows(team_with_campaign(id=3)))

    response = await client.get(f"{base()}/3")

    assert response.status_code == 200
    assert response.json()["campaign"] is None


async def test_get_team_not_in_workspace_404(client, login, task_session, osm_session):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))  # assert_team_in_workspace -> False
    response = await client.get(f"{base()}/999")
    assert response.status_code == 404


async def test_get_team_workspace_missing_404(client, login, task_session):
    login(member())
    task_session.queue(fakes.empty())
    response = await client.get(f"{base()}/3")
    assert response.status_code == 404


# === PUT "/{team_id}" update team ==========================================


async def test_update_team_requires_lead(client, login):
    login(factories.make_user_info())
    response = await client.put(f"{base()}/1", json={"name": "Renamed"})
    assert response.status_code == 403


async def test_update_team_as_lead(client, login, lead, task_session, osm_session):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(factories.make_team(id=1, name="Old")),  # update -> get(id)
    )

    response = await client.put(f"{base()}/1", json={"name": "Renamed"})

    assert response.status_code == 204
    assert osm_session.commits == 1


async def test_update_team_without_campaign_fields_keeps_campaign(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    team = team_with_campaign()
    osm_session.queue(fakes.scalar(True), fakes.rows(team))

    response = await client.put(f"{base()}/1", json={"name": "Renamed"})

    assert response.status_code == 204
    assert team.name == "Renamed"
    assert team.campaign_id == CAMPAIGN_ID
    assert team.campaign_code == "ABC123"


async def test_update_team_sets_campaign(
    client, login, poc, task_session, osm_session, pg_codes
):
    login(poc)
    ws_ok(task_session)
    team = factories.make_team(id=1, name="Old")
    osm_session.queue(fakes.scalar(True), fakes.rows(team))

    response = await client.put(f"{base()}/1", json={"name": "Old", **CAMPAIGN})

    assert response.status_code == 204
    assert team.campaign_id == CAMPAIGN_ID
    assert team.campaign_code == "ABC123"


async def test_update_team_campaign_needs_poc(
    client, login, lead, task_session, osm_session, pg_codes
):
    login(lead)
    ws_ok(task_session)
    team = factories.make_team(id=1, name="Old")
    # The team is queued so that a write getting past the 403 would show.
    osm_session.queue(fakes.scalar(True), fakes.rows(team))

    response = await client.put(f"{base()}/1", json={"name": "Old", **CAMPAIGN})

    assert response.status_code == 403
    assert team.campaign_id is None
    assert osm_session.commits == 0


async def test_update_team_null_campaign_clears_it(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    team = team_with_campaign()
    osm_session.queue(fakes.scalar(True), fakes.rows(team))

    response = await client.put(
        f"{base()}/1",
        json={"name": "Alpha", "campaignId": None, "campaignCode": None},
    )

    assert response.status_code == 204
    assert team.campaign_id is None
    assert team.campaign_code is None


async def test_update_team_not_in_workspace_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.put(f"{base()}/1", json={"name": "Renamed"})
    assert response.status_code == 404


# === DELETE "/{team_id}" delete team =======================================


async def test_delete_team_requires_lead(client, login):
    login(factories.make_user_info())
    response = await client.delete(f"{base()}/1")
    assert response.status_code == 403


async def test_delete_team_as_lead(client, login, lead, task_session, osm_session):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(True))  # assert_team_in_workspace; delete follows
    response = await client.delete(f"{base()}/1")
    assert response.status_code == 204
    assert osm_session.commits == 1


async def test_delete_team_not_in_workspace_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.delete(f"{base()}/1")
    assert response.status_code == 404


# === GET "/{team_id}/members" list members =================================


async def test_get_members_returns_users(client, login, task_session, osm_session):
    login(member())
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(factories.make_user(id=1, display_name="Mem")),  # get_members
    )

    response = await client.get(f"{base()}/1/members")

    assert response.status_code == 200
    assert response.json()[0]["display_name"] == "Mem"


async def test_get_members_team_not_in_workspace_404(
    client, login, task_session, osm_session
):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.get(f"{base()}/1/members")
    assert response.status_code == 404


# === POST "/{team_id}/members" join team ===================================


async def test_join_team_adds_current_user(client, login, task_session, osm_session):
    login(member())
    joining = factories.make_user(id=7, display_name="Joiner")
    joining_again = factories.make_user(id=7, display_name="Joiner")
    joining_again.teams = []  # not yet on the team
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(joining),  # get_current_user (scalar_one)
        fakes.rows(joining_again),  # add_member: load user w/ teams
        fakes.rows(factories.make_team(id=1, name="T")),  # add_member: get(team)
    )

    response = await client.post(f"{base()}/1/members")

    assert response.status_code == 200
    assert response.json()["id"] == 7
    assert osm_session.commits == 1


async def test_join_team_with_empty_body_is_self_join(
    client, login, task_session, osm_session
):
    # `{}` (no campaignCode) behaves like no body, as before codes existed.
    login(member())
    joining = factories.make_user(id=7, display_name="Joiner")
    joining_again = factories.make_user(id=7, display_name="Joiner")
    joining_again.teams = []
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(joining),  # find_current_user
        fakes.rows(joining_again),  # add_member: load user w/ teams
        fakes.rows(factories.make_team(id=1, name="T")),  # add_member: get(team)
    )

    response = await client.post(f"{base()}/1/members", json={})

    assert response.status_code == 200
    assert osm_session.commits == 1


async def test_join_team_not_in_workspace_404(client, login, task_session, osm_session):
    login(member())
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.post(f"{base()}/1/members")
    assert response.status_code == 404


# === PUT "/{team_id}/members/{user_id}" add member =========================


async def test_add_member_requires_lead(client, login):
    login(factories.make_user_info())
    response = await client.put(f"{base()}/1/members/5")
    assert response.status_code == 403


async def test_add_member_as_lead(client, login, lead, task_session, osm_session):
    login(lead)
    target = factories.make_user(id=5)
    target.teams = []
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(target),  # add_member: load user
        fakes.rows(factories.make_team(id=1, name="T")),  # add_member: get(team)
    )

    response = await client.put(f"{base()}/1/members/5")

    assert response.status_code == 204
    assert osm_session.commits == 1


async def test_add_member_missing_user_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.empty(),  # add_member: user not found
    )
    response = await client.put(f"{base()}/1/members/5")
    assert response.status_code == 404


async def test_add_member_team_not_in_workspace_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.put(f"{base()}/1/members/5")
    assert response.status_code == 404


# === DELETE "/{team_id}/members/{user_id}" remove member ===================


async def test_remove_member_requires_lead(client, login):
    login(factories.make_user_info())
    response = await client.delete(f"{base()}/1/members/5")
    assert response.status_code == 403


async def test_remove_member_as_lead(client, login, lead, task_session, osm_session):
    login(lead)
    team = factories.make_team(id=1, name="T")
    target = factories.make_user(id=5)
    target.teams = [team]  # currently a member
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.rows(target),  # remove_member: load user
        fakes.rows(team),  # remove_member: get(team)
    )

    response = await client.delete(f"{base()}/1/members/5")

    assert response.status_code == 204
    assert osm_session.commits == 1


async def test_remove_member_missing_user_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(
        fakes.scalar(True),  # assert_team_in_workspace
        fakes.empty(),  # remove_member: user not found
    )
    response = await client.delete(f"{base()}/1/members/5")
    assert response.status_code == 404


async def test_remove_member_team_not_in_workspace_404(
    client, login, lead, task_session, osm_session
):
    login(lead)
    ws_ok(task_session)
    osm_session.queue(fakes.scalar(False))
    response = await client.delete(f"{base()}/1/members/5")
    assert response.status_code == 404


# === GET "/{team_id}/invite" Join Team confirmation screen =================

OUTSIDE_PG = "99999999-9999-9999-9999-999999999999"


def outsider():
    """A signed-in user in none of the workspace's project groups."""
    return factories.make_user_info(project_group_ids=[OUTSIDE_PG])


def invite_url(code="ABC123", team_id=1, workspace_id=1):
    return f"{base(workspace_id)}/{team_id}/invite?code={code}"


@pytest.fixture
def tdei(monkeypatch):
    """Stub the TDEI lookups the invite route makes; tests adjust the state."""
    state = {
        "referral": TdeiReferralCode(
            code="ABC123",
            name="Team A onboarding",
            valid_from=datetime(2026, 12, 1, tzinfo=timezone.utc),
            valid_to=None,
        ),
        "referral_error": None,
        "pg_name": "Seattle (from TDEI)",
        "pg_lookups": [],
        "referral_lookups": [],
    }

    async def fake_referral(code):
        state["referral_lookups"].append(code)
        if state["referral_error"]:
            raise state["referral_error"]
        return state["referral"]

    async def fake_pg_name(pg_id, token):
        state["pg_lookups"].append(pg_id)
        return state["pg_name"]

    monkeypatch.setattr(team_routes, "fetch_tdei_referral_code", fake_referral)
    monkeypatch.setattr(team_routes, "fetch_tdei_project_group_name", fake_pg_name)
    return state


def queue_invite(task_session, osm_session, team=None, on_team=False):
    task_session.queue(fakes.rows(factories.make_workspace(id=1, title="Downtown")))
    osm_session.queue(
        fakes.rows(team or team_with_campaign()),  # get_by_invite -> get(id)
        fakes.scalar(on_team),  # is_member
    )


async def test_invite_for_user_outside_project_group(
    client, login, task_session, osm_session, tdei
):
    login(outsider())
    queue_invite(task_session, osm_session)

    response = await client.get(invite_url())

    assert response.status_code == 200
    assert response.json() == {
        "workspaceId": 1,
        "workspaceTitle": "Downtown",
        "teamId": 1,
        "teamName": "Alpha",
        "projectGroupId": factories.DEFAULT_PG_ID,
        "projectGroupName": "Seattle (from TDEI)",
        "campaignActive": True,
        "campaignName": "Team A onboarding",
        "campaignValidFrom": "2026-12-01T00:00:00Z",
        "campaignValidTo": None,
        "alreadyInProjectGroup": False,
        "alreadyOnTeam": False,
    }
    assert tdei["pg_lookups"] == [factories.DEFAULT_PG_ID]


async def test_invite_for_project_group_member_on_team(
    client, login, task_session, osm_session, tdei
):
    login(member())
    queue_invite(task_session, osm_session, on_team=True)

    response = await client.get(invite_url())

    assert response.status_code == 200
    body = response.json()
    assert body["alreadyInProjectGroup"] is True
    assert body["alreadyOnTeam"] is True
    # Name comes from the caller's membership; TDEI isn't asked.
    assert body["projectGroupName"] == f"PG {factories.DEFAULT_PG_ID}"
    assert tdei["pg_lookups"] == []


async def test_invite_expired_code_is_inactive(
    client, login, task_session, osm_session, tdei
):
    login(outsider())
    tdei["referral"] = None  # TDEI answered 410
    queue_invite(task_session, osm_session)

    response = await client.get(invite_url())

    assert response.status_code == 200
    body = response.json()
    assert body["campaignActive"] is False
    assert body["campaignName"] is None
    assert body["teamName"] == "Alpha"


async def test_invite_code_ignores_case(client, login, task_session, osm_session, tdei):
    login(outsider())
    queue_invite(task_session, osm_session)

    response = await client.get(invite_url(code="abc123"))

    assert response.status_code == 200
    # TDEI is asked about the team's code, not the caller's spelling of it.
    assert tdei["referral_lookups"] == ["ABC123"]


def workspace_not_looked_up(task_session):
    """Fail the test if the route reads the workspace: a bad invite must be
    rejected before that, so it can't reveal which workspace ids exist."""
    task_session.queue(
        fakes.raises(AssertionError("workspace looked up before the invite"))
    )


async def test_invite_wrong_code_404(client, login, task_session, osm_session, tdei):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.rows(team_with_campaign()))

    response = await client.get(invite_url(code="WRONG"))

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_team_without_campaign_404(
    client, login, task_session, osm_session, tdei
):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.rows(factories.make_team(id=1)))

    response = await client.get(invite_url())

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_team_in_other_workspace_404(
    client, login, task_session, osm_session, tdei
):
    login(outsider())
    workspace_not_looked_up(task_session)
    other = factories.make_team(
        id=1, workspace_id=2, campaign_id=CAMPAIGN_ID, campaign_code="ABC123"
    )
    osm_session.queue(fakes.rows(other))

    response = await client.get(invite_url())

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_missing_team_404(client, login, task_session, osm_session, tdei):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.empty())

    response = await client.get(invite_url())

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_missing_workspace_404(
    client, login, task_session, osm_session, tdei
):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.rows(team_with_campaign()))  # in workspace 1

    response = await client.get(invite_url(workspace_id=42))

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_team_whose_workspace_is_gone_404(
    client, login, task_session, osm_session, tdei
):
    # Same answer as any bad invite, not "Workspace with id N not found".
    login(outsider())
    osm_session.queue(
        fakes.rows(
            factories.make_team(
                id=1, workspace_id=42, campaign_id=CAMPAIGN_ID, campaign_code="ABC123"
            )
        )
    )
    task_session.queue(fakes.empty())

    response = await client.get(invite_url(workspace_id=42))

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"


async def test_invite_requires_code(client, login):
    login(outsider())
    response = await client.get(f"{base()}/1/invite")
    assert response.status_code == 422


async def test_invite_tdei_failure_502(client, login, task_session, osm_session, tdei):
    login(outsider())
    tdei["referral_error"] = HTTPException(status_code=502, detail="TDEI down")
    task_session.queue(fakes.rows(factories.make_workspace(id=1)))
    osm_session.queue(fakes.rows(team_with_campaign()))

    response = await client.get(invite_url())

    assert response.status_code == 502


# === POST "/{team_id}/members" with a campaign code (Join Team) ============


@pytest.fixture
def tdei_apply(monkeypatch):
    """Stub the TDEI apply call and the cache eviction; record both."""
    state = {"applied": [], "evicted": [], "error": None}

    async def fake_apply(code, token):
        if state["error"]:
            raise state["error"]
        state["applied"].append((code, token))

    monkeypatch.setattr(team_routes, "apply_tdei_referral_code", fake_apply)
    monkeypatch.setattr(team_routes, "evict_user_from_cache", state["evicted"].append)
    return state


def queue_code_join(task_session, osm_session, team=None):
    """Queue a full campaign-code join: invite checks, then the team add."""
    joining = factories.make_user(id=7, display_name="Joiner")
    joining_again = factories.make_user(id=7, display_name="Joiner")
    joining_again.teams = []
    task_session.queue(fakes.rows(factories.make_workspace(id=1)))
    osm_session.queue(
        fakes.rows(team or team_with_campaign()),  # get_by_invite -> get(id)
        fakes.rows(joining),  # find_current_user
        fakes.rows(joining_again),  # add_member: load user w/ teams
        fakes.rows(factories.make_team(id=1)),  # add_member: get(team)
    )


async def test_code_join_outside_project_group_applies_code(
    client, login, task_session, osm_session, tdei_apply
):
    user = outsider()
    login(user)
    queue_code_join(task_session, osm_session)

    response = await client.post(f"{base()}/1/members", json={"campaignCode": "ABC123"})

    assert response.status_code == 200
    assert response.json()["id"] == 7
    assert tdei_apply["applied"] == [("ABC123", "test-token")]
    assert tdei_apply["evicted"] == [user.user_uuid]
    assert osm_session.commits == 1


async def test_code_join_in_project_group_skips_apply(
    client, login, task_session, osm_session, tdei_apply
):
    login(member())
    queue_code_join(task_session, osm_session)

    response = await client.post(f"{base()}/1/members", json={"campaignCode": "ABC123"})

    assert response.status_code == 200
    assert tdei_apply["applied"] == []
    assert tdei_apply["evicted"] == []
    assert osm_session.commits == 1


@pytest.mark.parametrize(
    "team, code",
    [
        (team_with_campaign(), "WRONG"),
        (factories.make_team(id=1), "ABC123"),  # no campaign linked
        (
            factories.make_team(
                id=1, workspace_id=2, campaign_id=CAMPAIGN_ID, campaign_code="ABC123"
            ),
            "ABC123",
        ),
    ],
    ids=["wrong-code", "no-campaign", "other-workspace"],
)
async def test_code_join_bad_invite_404_applies_nothing(
    client, login, task_session, osm_session, tdei_apply, team, code
):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.rows(team))

    response = await client.post(f"{base()}/1/members", json={"campaignCode": code})

    assert response.status_code == 404
    assert tdei_apply["applied"] == []
    assert osm_session.commits == 0


async def test_code_join_missing_workspace_404(
    client, login, task_session, osm_session, tdei_apply
):
    login(outsider())
    workspace_not_looked_up(task_session)
    osm_session.queue(fakes.rows(team_with_campaign()))  # in workspace 1

    response = await client.post(
        f"{base(42)}/1/members", json={"campaignCode": "ABC123"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Invite not found"
    assert tdei_apply["applied"] == []


async def test_code_join_sends_the_teams_code_to_tdei(
    client, login, task_session, osm_session, tdei_apply
):
    login(outsider())
    queue_code_join(task_session, osm_session)

    response = await client.post(f"{base()}/1/members", json={"campaignCode": "abc123"})

    assert response.status_code == 200
    assert tdei_apply["applied"] == [("ABC123", "test-token")]


async def test_code_join_without_users_row_409_applies_nothing(
    client, login, task_session, osm_session, tdei_apply
):
    # No OSM users row yet (the token bridge hasn't made one): refuse before
    # the caller is added to the project group, which can't be undone.
    login(outsider())
    task_session.queue(fakes.rows(factories.make_workspace(id=1)))
    osm_session.queue(
        fakes.rows(team_with_campaign()),  # get_by_invite -> get(id)
        fakes.empty(),  # find_current_user
    )

    response = await client.post(f"{base()}/1/members", json={"campaignCode": "ABC123"})

    assert response.status_code == 409
    assert tdei_apply["applied"] == []
    assert tdei_apply["evicted"] == []
    assert osm_session.commits == 0


@pytest.mark.parametrize("status_code", [403, 502])
async def test_code_join_tdei_refusal_adds_nobody(
    client, login, task_session, osm_session, tdei_apply, status_code
):
    # 403 = TDEI answered 410 (expired code); 502 = TDEI failed.
    login(outsider())
    tdei_apply["error"] = HTTPException(status_code=status_code, detail="no")
    task_session.queue(fakes.rows(factories.make_workspace(id=1)))
    osm_session.queue(
        fakes.rows(team_with_campaign()),  # get_by_invite -> get(id)
        fakes.rows(factories.make_user(id=7)),  # find_current_user
    )

    response = await client.post(f"{base()}/1/members", json={"campaignCode": "ABC123"})

    assert response.status_code == status_code
    assert tdei_apply["evicted"] == []
    assert osm_session.commits == 0


async def test_code_join_rejects_blank_code(client, login):
    login(outsider())
    response = await client.post(f"{base()}/1/members", json={"campaignCode": ""})
    assert response.status_code == 422


async def test_join_without_body_still_needs_project_group(
    client, login, task_session, tdei_apply
):
    # The existing self-join is unchanged: no code, no way in from outside.
    login(outsider())
    task_session.queue(fakes.empty())  # getById guard -> NotFound

    response = await client.post(f"{base()}/1/members")

    assert response.status_code == 404
    assert tdei_apply["applied"] == []
