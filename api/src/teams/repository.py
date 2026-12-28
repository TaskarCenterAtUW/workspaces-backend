import hmac

from sqlalchemy import delete, exists, select
from sqlalchemy.orm import selectinload
from sqlmodel.ext.asyncio.session import AsyncSession

from api.core.exceptions import NotFoundException
from api.src.teams.schemas import (
    WorkspaceTeam,
    WorkspaceTeamCreate,
    WorkspaceTeamItem,
    WorkspaceTeamUpdate,
    WorkspaceTeamUser,
)
from api.src.users.schemas import User


class WorkspaceTeamRepository:

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_all(
        self, workspace_id: int, include_campaign: bool = False
    ) -> list[WorkspaceTeamItem]:
        result = await self.session.exec(  # pyright: ignore[reportCallIssue]
            select(WorkspaceTeam)
            .options(
                selectinload(WorkspaceTeam.users)  # pyright: ignore[reportArgumentType]
            )
            .where(
                WorkspaceTeam.workspace_id
                == workspace_id  # pyright: ignore[reportArgumentType]
            )
        )

        return [
            WorkspaceTeamItem.from_team(x, include_campaign)
            for x in result.scalars().all()
        ]

    async def get(self, id: int, load_members: bool = False) -> WorkspaceTeam:
        query = select(WorkspaceTeam).where(
            WorkspaceTeam.id == id  # pyright: ignore[reportArgumentType]
        )

        if load_members:
            query = query.options(
                selectinload(WorkspaceTeam.users)  # pyright: ignore[reportArgumentType]
            )

        result = await self.session.exec(  # pyright: ignore[reportCallIssue]
            query  # pyright: ignore[reportArgumentType]
        )
        team = result.scalar_one_or_none()

        if not team:
            raise NotFoundException(f"Team {id} not found")

        return team

    async def get_item(
        self, id: int, include_campaign: bool = False
    ) -> WorkspaceTeamItem:
        team = await self.get(id, load_members=True)
        item = WorkspaceTeamItem.from_team(team, include_campaign)

        return item

    async def assert_team_in_workspace(self, id: int, workspace_id: int):
        team_exists = await self.session.scalar(
            select(
                exists()
                .where(WorkspaceTeam.id == id)  # pyright: ignore[reportArgumentType]
                .where(
                    WorkspaceTeam.workspace_id
                    == workspace_id  # pyright: ignore[reportArgumentType]
                )
            )
        )

        if not team_exists:
            raise NotFoundException(f"Team {id} not in workspace {workspace_id}")

    # @test: Test that get_by_invite returns the team when it is in the workspace and the code matches its campaign code, ignoring case
    # @test: Test that get_by_invite raises the same NotFound when the team is missing, in another workspace, has no campaign, or the code doesn't match
    async def get_by_invite(
        self, id: int, workspace_id: int, code: str
    ) -> WorkspaceTeam:
        """The team an invite (workspace, team, code) points at.

        Every failure raises the same NotFound, so a caller can't tell a
        missing team from a wrong code.
        """
        not_found = NotFoundException("Invite not found")
        try:
            team = await self.get(id)
        except NotFoundException:
            raise not_found from None

        if (
            team.workspace_id != workspace_id
            or team.campaign_code is None
            # TDEI compares codes case-insensitively; so do we.
            or not hmac.compare_digest(
                team.campaign_code.upper().encode(), code.upper().encode()
            )
        ):
            raise not_found

        return team

    # @test: Test that is_member is true only when the user with that auth_uid is on the team
    async def is_member(self, id: int, auth_uid: str) -> bool:
        """Whether the user whose OSM ``auth_uid`` (the TDEI ``sub``) is given
        is on the team."""
        return bool(
            await self.session.scalar(
                select(
                    exists()
                    .where(
                        WorkspaceTeamUser.team_id
                        == id  # pyright: ignore[reportArgumentType]
                    )
                    .where(
                        WorkspaceTeamUser.user_id
                        == User.id  # pyright: ignore[reportArgumentType]
                    )
                    .where(
                        User.auth_uid == auth_uid  # pyright: ignore[reportArgumentType]
                    )
                )
            )
        )

    async def create(self, workspace_id: int, data: WorkspaceTeamCreate) -> int:
        team = WorkspaceTeam(
            name=data.name,
            workspace_id=workspace_id,
            campaign_id=data.campaignId,
            campaign_code=data.campaignCode,
        )

        self.session.add(team)
        await self.session.commit()
        await self.session.refresh(team)

        assert team.id is not None
        return team.id

    async def update(self, id: int, data: WorkspaceTeamUpdate):
        team = await self.get(id)
        team.name = data.name
        if data.campaign_fields_set:
            team.campaign_id = data.campaignId
            team.campaign_code = data.campaignCode

        self.session.add(team)
        await self.session.commit()

    async def delete(self, id: int) -> None:
        await self.session.execute(delete(WorkspaceTeam).where(WorkspaceTeam.id == id))  # type: ignore[arg-type]
        await self.session.commit()

    async def get_members(self, id: int) -> list[User]:
        result = await self.session.exec(  # pyright: ignore[reportCallIssue]
            select(User).where(  # pyright: ignore[reportArgumentType]
                User.teams.any(id=id)  # pyright: ignore[reportAttributeAccessIssue]
            )
        )

        return result.scalars().all()

    async def add_member(self, id: int, user_id: int):
        user_result = await self.session.exec(  # pyright: ignore[reportCallIssue]
            select(User)
            .options(selectinload(User.teams))  # pyright: ignore[reportArgumentType]
            .where(User.id == user_id)  # pyright: ignore[reportArgumentType]
        )
        user = user_result.scalar_one_or_none()

        if not user:
            raise NotFoundException(f"User {user_id} does not exist")

        team = await self.get(id)

        if team in user.teams:
            return

        user.teams.append(team)
        self.session.add(user)
        await self.session.commit()

    async def remove_member(self, id: int, user_id: int):
        user_result = await self.session.exec(  # pyright: ignore[reportCallIssue]
            select(User)
            .options(selectinload(User.teams))  # pyright: ignore[reportArgumentType]
            .where(User.id == user_id)  # pyright: ignore[reportArgumentType]
        )
        user = user_result.scalar_one_or_none()

        if not user:
            raise NotFoundException(f"User {user_id} does not exist")

        team = await self.get(id)

        if team not in user.teams:
            return

        user.teams.remove(team)
        self.session.add(user)
        await self.session.commit()
