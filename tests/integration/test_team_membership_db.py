"""``WorkspaceTeamRepository.is_member`` against a real database.

The route tests queue its answer, so the join between ``team_user`` and
``users`` never runs there. This runs the query itself.
"""

from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel.ext.asyncio.session import AsyncSession

from api.src.teams.repository import WorkspaceTeamRepository

pytestmark = pytest.mark.integration


async def _insert_user(conn, auth_uid: str, tag: str) -> int:
    return (
        await conn.execute(
            text(
                "INSERT INTO users (auth_uid, email, display_name, auth_provider) "
                "VALUES (:auth_uid, :email, :display_name, 'TDEI') RETURNING id"
            ),
            {
                "auth_uid": auth_uid,
                "email": f"{tag}@example.com",
                "display_name": f"Member {tag}",
            },
        )
    ).scalar_one()


async def _insert_team(conn, name: str) -> int:
    return (
        await conn.execute(
            text(
                "INSERT INTO teams (name, workspace_id) VALUES (:name, 1) RETURNING id"
            ),
            {"name": name},
        )
    ).scalar_one()


async def test_is_member_matches_only_that_user_on_that_team(_migrated_db):
    _task_url, osm_url = _migrated_db
    tag = uuid4().hex[:8]
    on_team, on_other_team = str(uuid4()), str(uuid4())
    engine = create_async_engine(osm_url)
    team_ids: list[int] = []
    try:
        async with engine.begin() as conn:
            member_id = await _insert_user(conn, on_team, f"a{tag}")
            other_id = await _insert_user(conn, on_other_team, f"b{tag}")
            team = await _insert_team(conn, f"Team {tag}")
            other_team = await _insert_team(conn, f"Other {tag}")
            team_ids = [team, other_team]
            await conn.execute(
                text("INSERT INTO team_user (team_id, user_id) VALUES (:t, :u)"),
                [{"t": team, "u": member_id}, {"t": other_team, "u": other_id}],
            )

        async with AsyncSession(engine) as session:
            repo = WorkspaceTeamRepository(session)
            assert await repo.is_member(team, on_team) is True
            # On a team, just not this one.
            assert await repo.is_member(team, on_other_team) is False
            # No users row at all, while the team does have members.
            assert await repo.is_member(team, str(uuid4())) is False
            assert await repo.is_member(other_team, on_other_team) is True
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM team_user WHERE team_id = ANY(:ids)"),
                {"ids": team_ids},
            )
            await conn.execute(
                text("DELETE FROM teams WHERE id = ANY(:ids)"), {"ids": team_ids}
            )
            await conn.execute(
                text("DELETE FROM users WHERE auth_uid = ANY(:uids)"),
                {"uids": [on_team, on_other_team]},
            )
        await engine.dispose()
