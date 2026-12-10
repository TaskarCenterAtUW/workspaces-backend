from datetime import datetime
from typing import TYPE_CHECKING, Self
from uuid import UUID

from pydantic import model_validator
from sqlmodel import Field, Relationship, SQLModel

if TYPE_CHECKING:
    from api.src.users.schemas import User


# @test: Test that this class matches the Alembic-defined database schema
# @test: Test that the foreign key references are correct and that the relationships are correctly defined
# @test: Test that any values from Python are properly serialized to the database and that any values from the database are properly deserialized to Python
# @test: Test that any serialization/deserialization doesn't lose any precision or data
class WorkspaceTeamUser(SQLModel, table=True):
    """Team to User link table"""

    __tablename__ = "team_user"  # type: ignore[assignment]

    team_id: int | None = Field(default=None, primary_key=True, foreign_key="teams.id")
    user_id: int | None = Field(default=None, primary_key=True, foreign_key="users.id")


class WorkspaceTeamBase(SQLModel):
    """Shared fields for workspace teams"""

    name: str = Field(min_length=1)


# @test: Test that this class matches the Alembic-defined database schema
# @test: Test that the foreign key references are correct and that the relationships are correctly defined
# @test: Test that any values from Python are properly serialized to the database and that any values from the database are properly deserialized to Python
# @test: Test that any serialization/deserialization doesn't lose any precision or data
class WorkspaceTeam(WorkspaceTeamBase, table=True):
    """Workspace teams"""

    __tablename__ = "teams"  # type: ignore[assignment]

    id: int | None = Field(default=None, primary_key=True)
    workspace_id: int = Field(index=True)

    # The TDEI campaign (referral code) linked to this team, if any. Its code
    # goes in the team's invite QR so someone outside the project group can
    # join the group and the team in one go. TDEI owns the campaign itself
    # (name, validity, revocation); we keep only what the QR and the join
    # check need. Both are set together or both are null.
    campaign_id: UUID | None = Field(default=None)
    campaign_code: str | None = Field(default=None)

    # TODO: map this to actual users
    users: list["User"] = Relationship(
        back_populates="teams", link_model=WorkspaceTeamUser
    )


class WorkspaceTeamCampaign(SQLModel):
    """The TDEI campaign linked to a team"""

    id: UUID
    code: str


# @test: Test that campaign is only populated when include_campaign is set and the team has a campaign
class WorkspaceTeamItem(WorkspaceTeamBase):
    """Existing workspace team DTO"""

    id: int
    member_count: int
    # Only filled in for workspace leads: the code lets anyone holding it
    # join the project group, so it is not shown to every member.
    campaign: WorkspaceTeamCampaign | None = None

    @classmethod
    def from_team(cls, team: WorkspaceTeam, include_campaign: bool = False) -> Self:
        assert team.id is not None  # persisted team always has an id
        campaign = None
        if (
            include_campaign
            and team.campaign_id is not None
            and team.campaign_code is not None
        ):
            campaign = WorkspaceTeamCampaign(
                id=team.campaign_id, code=team.campaign_code
            )
        return cls(
            id=team.id,
            name=team.name,
            member_count=len(team.users),
            campaign=campaign,
        )


# @test: Test that campaignId and campaignCode must be given together (both set or both null)
# @test: Test that a blank campaignCode is rejected
class WorkspaceTeamCampaignFields(SQLModel):
    """Optional campaign link accepted when creating or updating a team"""

    campaignId: UUID | None = None
    campaignCode: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def validate_campaign_pair(self) -> Self:
        if (self.campaignId is None) != (self.campaignCode is None):
            raise ValueError("campaignId and campaignCode must be set together")
        return self

    @property
    def campaign_fields_set(self) -> bool:
        """Whether the client sent the campaign at all (null clears it)."""
        return bool({"campaignId", "campaignCode"} & self.model_fields_set)


class WorkspaceTeamCreate(WorkspaceTeamBase, WorkspaceTeamCampaignFields):
    """New workspace team DTO"""


class WorkspaceTeamUpdate(WorkspaceTeamBase, WorkspaceTeamCampaignFields):
    """Modify workspace team DTO

    Leaving the campaign fields out keeps the team's campaign as it is, so a
    client that only renames a team doesn't unlink it. Sending both as null
    unlinks it.
    """


class WorkspaceTeamInvite(SQLModel):
    """What the Join Team confirmation screen shows for a team invite

    Returned to callers who may be outside the workspace's project group, so it
    carries names and flags only: no members, no workspace data.
    """

    workspaceId: int
    workspaceTitle: str
    teamId: int
    teamName: str
    projectGroupId: UUID
    projectGroupName: str | None
    # False when TDEI no longer accepts the code (expired, inactive or
    # deleted). The screen then shows an error and disables Join Team.
    campaignActive: bool
    campaignName: str | None
    campaignValidFrom: datetime | None
    campaignValidTo: datetime | None
    alreadyInProjectGroup: bool
    alreadyOnTeam: bool


# @test: Test that a blank campaignCode is rejected
class WorkspaceTeamJoin(SQLModel):
    """Body of a Join Team request.

    ``campaignCode`` is sent when the user clicks Join Team on a team invite
    QR. Without it (or with no body at all) the request is the plain self-join.
    """

    campaignCode: str | None = Field(default=None, min_length=1)
