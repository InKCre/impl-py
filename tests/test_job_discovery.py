"""Discovery reads exact candidates; execution still owns dynamic eligibility."""

from unittest.mock import AsyncMock, patch

import pytest

from inkcre_core import current_core
from inkcre_core.business.job import JobManager
from inkcre_core.persistence.job.repository import JobRepository
from inkcre_core.schemas.job import JobModel, JobTypeModel


def test_discovery_with_no_handlers_still_expires_jobs(
  async_runner, job_execution, monkeypatch
):
  monkeypatch.setattr(JobManager, "_handlers", {})
  with (
    patch("inkcre_core.business.job.job_uow") as discovery_uow,
    patch.object(JobManager, "expire_overdue", new_callable=AsyncMock) as expire,
  ):
    async_runner.run(JobManager.check())
  discovery_uow.assert_not_called()
  expire.assert_awaited_once()


@pytest.mark.database
def test_discovery_projects_only_ids_of_matching_pending_jobs(async_runner):
  async def probe():
    # Roll back this private catalog and its Jobs together when the session exits.
    async with current_core().sessions() as session:
      local, remote = ("test.discovery.local", "test.discovery.remote")
      for name in (local, remote):
        session.add(JobTypeModel(id=name, description=name, default_timeout_seconds=60))
      await session.flush()
      jobs = JobRepository(session)
      pending, running, _ = [
        await jobs.create(JobModel(type=name, timeout_seconds=60))
        for name in (local, local, remote)
      ]
      assert running.id is not None
      assert await jobs.claim(running.id) is not None
      with patch.object(session, "scalars", wraps=session.scalars) as read:
        assert await jobs.pending_ids((local,)) == (pending.id,)
      assert read.await_args is not None
      statement = read.await_args.args[0]
      assert list(statement.selected_columns.keys()) == ["id"]

  async_runner.run(probe())
