from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from inkcre_core.business.semantic_retrieval import job
from inkcre_core.context import CoreOptions
from inkcre_core.database_contract.jobs import EmbeddingMaintenanceOptions


def test_busy_media_profile_does_not_starve_text(monkeypatch, async_runner):
  last = []
  scheduled = []
  pending = AsyncMock(return_value=[2, 3, 5])
  options = CoreOptions(paused_index_storage_ids=frozenset({4}))

  @asynccontextmanager
  async def targets():
    yield SimpleNamespace(discover=AsyncMock(), pending=pending)

  async def list_jobs(**kwargs):
    return (last if kwargs["status"] is None else []), None

  @asynccontextmanager
  async def jobs():
    yield SimpleNamespace(
      jobs=SimpleNamespace(
        try_admission_lock=AsyncMock(return_value=True), list_jobs=list_jobs
      )
    )

  async def enqueue(kind, parameters, uow):
    last[:] = [SimpleNamespace(parameters=parameters)]
    scheduled.append(parameters["profile"])

  monkeypatch.setattr(
    job, "current_core", lambda: SimpleNamespace(accepting_jobs=True, options=options)
  )
  monkeypatch.setattr(job, "media_uow", targets)
  monkeypatch.setattr(job, "job_uow", jobs)
  monkeypatch.setattr(
    job.SemanticRetrievalManager, "can_maintain", AsyncMock(return_value=True)
  )
  monkeypatch.setattr(job.JobManager, "create_in_uow", enqueue)
  monkeypatch.setattr(job.JobManager, "notify_worker", AsyncMock())
  for _ in range(4):
    assert async_runner.run(
      job.schedule_automatic_semantic_maintenance(EmbeddingMaintenanceOptions())
    )
  pending.assert_awaited_with(paused_media_storages=options.paused_index_storage_ids)
  assert scheduled == [2, 3, 5, 2]
