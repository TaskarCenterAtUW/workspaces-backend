"""JobRepository against a real database (``jobs`` lives in the OSM database).

getById scopes by workspace inside its query, which a FakeSession can't
evaluate, so these run against PostGIS. The forced insert failure in
``create`` is a unit test (tests/unit/test_job_repository.py).
"""

import random
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel.ext.asyncio.session import AsyncSession

from api.core.exceptions import ForbiddenException, NotFoundException
from api.src.workspaces.jobs.repository import JobRepository
from api.src.workspaces.jobs.schemas import JobCreate
from tests.support.factories import make_user_info

pytestmark = pytest.mark.integration


@pytest.fixture
async def jobs(_migrated_db) -> AsyncIterator[tuple[JobRepository, int, int]]:
    """A JobRepository on a real OSM session, plus two workspace ids no other
    test uses (``jobs.workspace_id`` has no foreign key)."""
    _task_url, osm_url = _migrated_db
    engine = create_async_engine(osm_url, poolclass=NullPool)
    mine = random.randint(10**8, 2 * 10**8)
    other = mine + 1
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield JobRepository(session), mine, other
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text("DELETE FROM jobs WHERE workspace_id IN (:mine, :other)"),
                {"mine": mine, "other": other},
            )
        await engine.dispose()


def _job(workspace_id: int, **request) -> JobCreate:
    return JobCreate(
        job_type="workspace-import",
        status="requested",
        request=request,
        workspace_id=workspace_id,
    )


async def test_create_returns_the_job_with_its_new_id(jobs):
    repo, mine, _other = jobs
    member = make_user_info(accessible_workspace_ids={"pg": [mine]})

    job = await repo.create(member, _job(mine, source="tdei"))

    assert job.id is not None
    assert (await repo.getById(member, job.id)).request == {"source": "tdei"}


async def test_get_by_id_only_finds_jobs_in_accessible_workspaces(jobs):
    repo, mine, other = jobs
    member = make_user_info(accessible_workspace_ids={"pg": [mine]})
    outsider = make_user_info(accessible_workspace_ids={"pg": [other]})
    job = await repo.create(member, _job(mine))

    assert (await repo.getById(member, job.id)).id == job.id
    with pytest.raises(NotFoundException):
        await repo.getById(outsider, job.id)
    with pytest.raises(NotFoundException):
        await repo.getById(member, job.id + 10**6)


async def test_get_workspace_jobs_lists_only_that_workspace(jobs):
    repo, mine, other = jobs
    member = make_user_info(accessible_workspace_ids={"pg": [mine, other]})
    first = await repo.create(member, _job(mine))
    second = await repo.create(member, _job(mine))
    await repo.create(member, _job(other))

    listed = await repo.getWorkspaceJobs(member, mine)

    assert {j.id for j in listed} == {first.id, second.id}


async def test_get_workspace_jobs_is_forbidden_to_non_contributors(jobs):
    repo, mine, other = jobs
    outsider = make_user_info(accessible_workspace_ids={"pg": [other]})

    with pytest.raises(ForbiddenException):
        await repo.getWorkspaceJobs(outsider, mine)
