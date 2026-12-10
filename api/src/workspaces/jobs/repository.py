from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from api.core.exceptions import (
    AlreadyExistsException,
    ForbiddenException,
    NotFoundException,
)
from api.core.security import UserInfo
from api.src.workspaces.jobs.schemas import Job, JobCreate, JobPatch


class JobRepository:

    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _accessible_workspace_ids(current_user: UserInfo) -> list[int]:
        workspace_ids: list[int] = []
        for ids in current_user.accessibleWorkspaceIds.values():
            workspace_ids.extend(ids)
        return workspace_ids

    # @test: Test that create inserts the job and returns it with the id the database assigned
    # @test: Test that a constraint violation on insert rolls back and raises AlreadyExistsException naming the workspace, since the job has no id yet
    async def create(self, current_user: UserInfo, job_data: JobCreate) -> Job:
        # if not current_user.isWorkspaceContributor(job_data.workspace_id):
        #     raise ForbiddenException(
        #         "User does not have permissions to create a job in that workspace."
        #     )
        # Not needed as this may be during the initial creation. There is no API call to create a job.
        # The job is created internally when a workspace is created. So, we don't need to check for permissions here.

        job = Job(**job_data.model_dump())

        try:
            self.session.add(job)
            await self.session.commit()
            await self.session.refresh(job)
            return job
        except IntegrityError:
            await self.session.rollback()
            # The insert failed, so the job never got an id to report.
            raise AlreadyExistsException(
                f"Could not create the job for workspace {job_data.workspace_id}: "
                "it conflicts with an existing job"
            )

    # @test: Test that getById returns a job in a workspace the user can access
    # @test: Test that getById raises NotFound for a missing job, and for a job in a workspace the user can't access
    async def getById(self, current_user: UserInfo, job_id: int) -> Job:
        accessible_workspace_ids = self._accessible_workspace_ids(current_user)

        query = select(Job).where(
            (Job.id == job_id)
            & (Job.workspace_id.in_(accessible_workspace_ids))  # type: ignore[attr-defined]
        )
        result = await self.session.execute(query)
        job = result.scalar_one_or_none()

        if not job:
            raise NotFoundException(f"Job with id {job_id} not found")

        return job

    async def update(
        self,
        current_user: UserInfo,
        job_id: int,
        job_data: JobPatch,
        ignore_permissions: bool = False,
    ) -> Job:
        if ignore_permissions:
            existing_job = await self.session.get(Job, job_id)
            if not existing_job:
                raise NotFoundException(f"Job with id {job_id} not found")
            # Proceed with the update since the job exists
            for key, value in job_data.model_dump(exclude_unset=True).items():
                setattr(existing_job, key, value)  # Ignore if attribute does not exist
            await self.session.commit()
            await self.session.refresh(existing_job)
            return existing_job
        else:
            accessible_workspace_ids = self._accessible_workspace_ids(current_user)
            # Check if the job exists and is accessible
            existing_job = await self.session.get(Job, job_id)
            if not existing_job or existing_job.workspace_id not in accessible_workspace_ids:  # type: ignore[attr-defined]
                raise NotFoundException(
                    f"Job with id {job_id} not found or not accessible"
                )
            # Proceed with the update since the job exists and is accessible
            for key, value in job_data.model_dump(exclude_unset=True).items():
                setattr(existing_job, key, value)  # Ignore if attribute does not exist
            await self.session.commit()
            await self.session.refresh(existing_job)
            return existing_job

    # @test: Test that getWorkspaceJobs lists the workspace's jobs for a contributor
    # @test: Test that getWorkspaceJobs raises Forbidden, without querying, for a user who isn't a contributor in the workspace
    async def getWorkspaceJobs(
        self, current_user: UserInfo, workspace_id: int
    ) -> list[Job]:
        if not current_user.isWorkspaceContributor(workspace_id):
            raise ForbiddenException(
                "User does not have permissions to view jobs in that workspace."
            )

        query = select(Job).where(
            Job.workspace_id == workspace_id  # pyright: ignore[reportArgumentType]
        )
        result = await self.session.execute(query)
        return list(result.scalars().all())
