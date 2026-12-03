from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlmodel.ext.asyncio.session import AsyncSession

from api.core.database import get_osm_session, get_task_session
from api.core.exceptions import NotFoundException
from api.core.security import (
    UserInfo,
    apply_tdei_referral_code,
    evict_user_from_cache,
    fetch_tdei_pg_referral_code,
    fetch_tdei_project_group_name,
    fetch_tdei_referral_code,
    same_uuid,
    validate_token,
)
from api.src.teams.repository import WorkspaceTeamRepository
from api.src.teams.schemas import (
    WorkspaceTeamCampaignFields,
    WorkspaceTeamCreate,
    WorkspaceTeamInvite,
    WorkspaceTeamItem,
    WorkspaceTeamJoin,
    WorkspaceTeamUpdate,
)
from api.src.users.repository import UserRepository
from api.src.users.schemas import User
from api.src.workspaces.repository import WorkspaceRepository
from api.src.workspaces.schemas import Workspace

router = APIRouter(prefix="/workspaces/{workspace_id}/teams", tags=["teams"])


def get_workspace_repo(
    session: AsyncSession = Depends(get_task_session),
) -> WorkspaceRepository:
    repo = WorkspaceRepository(session)
    return repo


def get_user_repo(
    session: AsyncSession = Depends(get_osm_session),
) -> UserRepository:
    repository = UserRepository(session)
    return repository


def get_team_repo(
    session: AsyncSession = Depends(get_osm_session),
) -> WorkspaceTeamRepository:
    repo = WorkspaceTeamRepository(session)
    return repo


# @test: Test that linking a campaign requires the caller to be a POC of the workspace's project group (403 for a lead who isn't)
# @test: Test that linking a campaign the project group doesn't have, or whose id doesn't match the code, returns 422
# @test: Test that linking an inactive or expired campaign returns 422
# @test: Test that the stored code takes TDEI's spelling of it
async def verify_campaign_link(
    current_user: UserInfo, workspace: Workspace, data: WorkspaceTeamCampaignFields
) -> None:
    """Check a campaign a team is being linked to; no-op when unlinking.

    Only a POC of the workspace's project group may link one. TDEI lets only
    POCs list a group's codes, and that list is the only way to confirm a code
    belongs to this group. An unchecked code from another group would add
    everyone who joins through the QR to that group. Unlinking can't do that,
    so any lead may unlink. On success, ``data.campaignCode`` is replaced by
    TDEI's spelling of the code.
    """
    if data.campaignId is None or data.campaignCode is None:
        return

    pg_id = str(workspace.tdeiProjectGroupId)
    if not current_user.isProjectGroupPoc(pg_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a POC of the project group can link a campaign to a team",
        )

    found = await fetch_tdei_pg_referral_code(
        pg_id, data.campaignCode, current_user.credentials
    )
    if found is None or not same_uuid(found.id, data.campaignId):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This campaign isn't one of the project group's campaigns",
        )
    if not found.is_usable:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This campaign is expired or inactive",
        )

    data.campaignCode = found.code


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace member of any level
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly calls the repository to fetch the team from the database
# @test: Test that this method properly handles inputs that match the schema in WorkspaceTeamItem
# @test: Test that each team's campaign is returned to workspace leads and hidden (null) from other members


@router.get("")
async def get_all_teams_for_workspace(
    workspace_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> list[WorkspaceTeamItem]:
    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    return await team_repo.get_all(
        workspace_id, include_campaign=current_user.isWorkspaceLead(workspace_id)
    )


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace lead
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly calls the repository to add the team to the database
# @test: Test that this method properly handles inputs that match the schema in WorkspaceTeamCreate
# @test: Test that a campaignId/campaignCode pair is stored on the new team after verify_campaign_link passes


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_team_for_workspace(
    workspace_id: int,
    team: WorkspaceTeamCreate,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> int:
    if not current_user.isWorkspaceLead(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace leads can create teams",
        )

    # Repo guards if workspace doesn't exist or user cannot access:
    workspace = await workspace_repo.getById(current_user, workspace_id)
    await verify_campaign_link(current_user, workspace, team)
    return await team_repo.create(workspace_id, team)


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace member of any level
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly calls the repository to fetch the team from the database
# @test: Test that this method properly handles inputs that match the schema in WorkspaceTeamItem
# @test: Test that the team's campaign is returned to workspace leads and hidden (null) from other members


@router.get("/{team_id}")
async def get_team_for_workspace(
    workspace_id: int,
    team_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> WorkspaceTeamItem:
    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    return await team_repo.get_item(
        team_id, include_campaign=current_user.isWorkspaceLead(workspace_id)
    )


# @test: Test that a user outside the workspace's project group gets the invite when the code matches the team's campaign
# @test: Test that a missing workspace, a team in another workspace, a team without a campaign, and a wrong code all return 404
# @test: Test that an expired or inactive code (TDEI 410) returns 200 with campaignActive false
# @test: Test that alreadyInProjectGroup and alreadyOnTeam reflect the caller
# @test: Test that the project group name comes from the caller's membership when they are in the group, and from TDEI otherwise
# @test: Test that a TDEI failure looking up the code returns 502


@router.get("/{team_id}/invite")
async def get_team_invite(
    workspace_id: int,
    team_id: int,
    code: str = Query(min_length=1),
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> WorkspaceTeamInvite:
    """Data for the Join Team confirmation screen. Changes nothing.

    Authorized by the team's campaign code, not by membership: the people a
    team QR is for are often not in the project group yet, so the usual
    ``getById`` access check would answer 404. The code is checked first, and
    only names and flags are returned.
    """
    team = await team_repo.get_by_invite(team_id, workspace_id, code)
    workspace = await _invite_workspace(workspace_repo, workspace_id)
    assert team.campaign_code is not None  # get_by_invite checked it
    referral = await fetch_tdei_referral_code(team.campaign_code)

    pg_id = str(workspace.tdeiProjectGroupId)
    membership = next(
        (
            pg
            for pg in current_user.projectGroups
            if same_uuid(pg.project_group_id, pg_id)
        ),
        None,
    )
    pg_name = (
        membership.project_group_name
        if membership
        else await fetch_tdei_project_group_name(pg_id, current_user.credentials)
    )

    assert team.id is not None
    return WorkspaceTeamInvite(
        workspaceId=workspace_id,
        workspaceTitle=workspace.title,
        teamId=team.id,
        teamName=team.name,
        projectGroupId=workspace.tdeiProjectGroupId,
        projectGroupName=pg_name,
        campaignActive=referral is not None,
        campaignName=referral.name if referral else None,
        campaignValidFrom=referral.valid_from if referral else None,
        campaignValidTo=referral.valid_to if referral else None,
        alreadyInProjectGroup=membership is not None,
        alreadyOnTeam=await team_repo.is_member(team_id, str(current_user.user_uuid)),
    )


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace lead
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team
# @test: Test that this endpoint properly calls the repository to remove the team from the workspace
# @test: Test that this method properly handles inputs that match the schema in WorkspaceTeamUpdate
# @test: Test that this method properly calls the repo to update the team
# @test: Test that omitting the campaign fields keeps the team's campaign, and sending both as null clears it (any lead may unlink)
# @test: Test that setting a campaign goes through verify_campaign_link


@router.put("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def update_team_for_workspace(
    workspace_id: int,
    team_id: int,
    team: WorkspaceTeamUpdate,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
):
    if not current_user.isWorkspaceLead(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace leads can update teams",
        )

    # Repo guards if workspace doesn't exist or user cannot access:
    workspace = await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    if team.campaign_fields_set:
        await verify_campaign_link(current_user, workspace, team)
    await team_repo.update(team_id, team)


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace lead
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team
# @test: Test that this endpoint properly calls the repository to remove the team from the workspace


@router.delete("/{team_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_team_from_workspace(
    workspace_id: int,
    team_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
):
    if not current_user.isWorkspaceLead(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace leads can delete teams",
        )

    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    await team_repo.delete(team_id)


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a member team
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the team is not associated with the workspace
# @test: Test that this endpoint properly handles the case where the user is not a member of the workspace passed
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team passed
# @test: Test that this endpoint properly calls the repository to fetch the users of the team


@router.get("/{team_id}/members")
async def get_members_in_workspace_team(
    workspace_id: int,
    team_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> list[User]:
    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    return await team_repo.get_members(team_id)


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a member of the workspace via the team
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the user is not a member of the workspace passed
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team passed
# @test: Test that this endpoint properly calls the repository to add the user to the team
# @test: Test that with a campaignCode, a user outside the project group has the code applied on TDEI, their cached permissions evicted, and is added to the team
# @test: Test that with a campaignCode, a user already in the project group is added to the team without applying the code
# @test: Test that with a campaignCode, a wrong code, a team without a campaign, or a team in another workspace returns 404 and applies nothing
# @test: Test that with a campaignCode, an expired code (TDEI 410) returns 403 and adds nobody to the team
# @test: Test that with a campaignCode, a TDEI failure returns 502 and adds nobody to the team


@router.post("/{team_id}/members")
async def join_workspace_team(
    workspace_id: int,
    team_id: int,
    body: WorkspaceTeamJoin | None = None,
    workspace_repo=Depends(get_workspace_repo),
    user_repo=Depends(get_user_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
) -> User:
    """Add the caller to a team.

    Without a ``campaignCode`` (no body, or a body without one) this is the
    existing self-join: any member of the workspace's project group may join
    any of its teams.

    With a ``campaignCode`` (sent when the user clicks Join Team on a team
    invite QR) the code is the authorization instead: it must match the team's
    campaign. A caller outside the project group is first added to it by
    applying the code on TDEI. Both memberships change only here, never when
    the invite is opened. Repeating the call is safe: a caller already in the
    group skips the TDEI call, and adding an existing member is a no-op.

    Everything that can fail is checked before the code is applied, because
    joining the project group on TDEI can't be undone from here.
    """
    code = body.campaignCode if body else None
    if code is None:
        # Repo guards if workspace doesn't exist or user cannot access:
        await workspace_repo.getById(current_user, workspace_id)
        await team_repo.assert_team_in_workspace(team_id, workspace_id)
        user = await user_repo.get_current_user(current_user)
    else:
        team = await team_repo.get_by_invite(team_id, workspace_id, code)
        workspace = await _invite_workspace(workspace_repo, workspace_id)
        user = await user_repo.find_current_user(current_user)
        if user is None:
            # The OSM users row is made by the token bridge when a token is
            # first seen. Without it the caller can't be put on the team, so
            # don't add them to the project group either.
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Your account is not set up in Workspaces yet. "
                    "Sign out, sign in again and retry."
                ),
            )

        in_project_group = any(
            same_uuid(pg.project_group_id, workspace.tdeiProjectGroupId)
            for pg in current_user.projectGroups
        )
        if not in_project_group:
            # Send the team's own code, not the caller's spelling of it: the
            # two only compared equal after case folding.
            assert team.campaign_code is not None  # get_by_invite checked it
            await apply_tdei_referral_code(team.campaign_code, current_user.credentials)
            # Project groups are read from TDEI and cached per user; drop the
            # entry so the caller's next request sees the group they joined.
            evict_user_from_cache(current_user.user_uuid)

    await team_repo.add_member(team_id, user.id)
    return user


async def _invite_workspace(
    workspace_repo: WorkspaceRepository, workspace_id: int
) -> Workspace:
    """The workspace of an invite whose team and code have been checked.

    A team whose workspace is gone answers the same 404 as any bad invite, so
    the invite routes never say which workspace ids exist.
    """
    try:
        return await workspace_repo.getByIdUnchecked(workspace_id)
    except NotFoundException:
        raise NotFoundException("Invite not found") from None


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace lead
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the user does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team
# @test: Test that this endpoint doesn't allow changing teams the user doesn't have workspace lead permissions for, or users not already associated with the workspace
# @test: Test that this endpoint properly calls the repository to add the user to the team


@router.put("/{team_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def add_member_to_workspace_team(
    workspace_id: int,
    team_id: int,
    user_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
):
    if not current_user.isWorkspaceLead(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace leads can add team members",
        )

    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    await team_repo.add_member(team_id, user_id)


# @test: Test that this endpoint properly validates the user's permissions and returns a 403 if the user is not a workspace lead
# @test: Test that the endpoint properly validates that the team needs to be associated with this workspace and errors if not
# @test: Test that this endpoint properly handles any exceptions and returns a 500 if an unexpected error occurs
# @test: Test that this endpoint properly handles the case where the team does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the user does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the workspace does not exist and returns a 404
# @test: Test that this endpoint properly handles the case where the user is not associated with the team
# @test: Test that this endpoint properly handles the case where the workspace is not associated with the team
# @test: Test that this endpoint doesn't allow changing teams the user doesn't have workspace lead permissions for, or users not already associated with the team
# @test: Test that this endpoint properly calls the repository to remove the user from the team


@router.delete("/{team_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_member_from_workspace_team(
    workspace_id: int,
    team_id: int,
    user_id: int,
    workspace_repo=Depends(get_workspace_repo),
    team_repo=Depends(get_team_repo),
    current_user: UserInfo = Depends(validate_token),
):
    if not current_user.isWorkspaceLead(workspace_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only workspace leads can remove team members",
        )

    # Repo guards if workspace doesn't exist or user cannot access:
    await workspace_repo.getById(current_user, workspace_id)
    await team_repo.assert_team_in_workspace(team_id, workspace_id)
    await team_repo.remove_member(team_id, user_id)
