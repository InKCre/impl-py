"""Opt-in idle scheduling, including real transaction boundaries."""

import asyncio
import datetime
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy
import sqlmodel

from app.core import CORE
from app.demand import DemandScheduler
from app.settings import settings
from inkcre_core.business.cron import CronManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.peer import PeerManager
from inkcre_core.persistence.changes import watch_changes
from inkcre_core.persistence.uow import transaction
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm


@pytest.mark.database
async def test_only_committed_graph_mutations_signal_work():
  changes = []
  with watch_changes(CORE, changes.append):
    async with graph_uow() as graph:
      block = await graph.blocks.create(BlockForm(content="test", resolver="test.demand"))
      assert changes == []
    assert changes == ["lexical"]
    assert block.id is not None
    changes.clear()
    with pytest.raises(ValueError):
      async with graph_uow() as graph:
        await graph.blocks.edit_block(block.id, content="rollback")
        raise ValueError
    assert not changes
    async with transaction() as session:
      with pytest.raises(ValueError):
        async with session.begin_nested():
          await session.execute(
            sqlalchemy.update(type(block))
            .where(sqlmodel.col(type(block).id) == block.id)
            .values(content="rollback")
          )
          raise ValueError
      await session.execute(sqlalchemy.text("select 1"))
    assert not changes
    async with transaction() as session:
      async with session.begin_nested():
        await session.execute(
          sqlalchemy.update(type(block))
          .where(sqlmodel.col(type(block).id) == block.id)
          .values(content="accepted")
        )
      assert not changes
    assert changes == ["lexical"]
    changes.clear()
    async with graph_uow() as graph:
      await graph.blocks.delete(block.id)
    assert changes == ["lexical"]


async def test_scheduler_uses_clock_and_does_not_extend_recovery_on_reads(monkeypatch):
  now = 100.0
  runtime = DemandScheduler(settings, clock=lambda: now)
  jobs = AsyncMock(return_value=None)
  cron = AsyncMock(return_value=650.0)
  peer = AsyncMock(return_value=False)
  semantic = AsyncMock(return_value=None)
  monkeypatch.setattr("app.demand.maintain_semantic_index", semantic)
  lexical = AsyncMock(return_value=None)
  monkeypatch.setattr(JobManager, "check_and_plan", jobs)
  monkeypatch.setattr(CronManager, "check_and_plan", cron)
  monkeypatch.setattr(PeerManager, "maintain_on_demand", peer)
  monkeypatch.setattr("app.demand.maintain_index", lexical)

  await runtime.tick()
  for fn in (jobs, cron, peer, lexical, semantic):
    fn.assert_awaited_once()
  now += 599
  await runtime.tick()
  for fn in (jobs, cron, peer, lexical, semantic):
    fn.assert_awaited_once()
  runtime.activity()
  await runtime.tick()
  jobs.assert_awaited_once()
  now += 51
  await runtime.tick()
  assert cron.await_count == 2
  jobs.assert_awaited_once()
  now += 550
  await runtime.tick()
  assert jobs.await_count == 2
  assert lexical.await_count == 2
  now += 601
  runtime.activity()
  await runtime.tick()
  assert jobs.await_count == 3
  runtime.signal("jobs")
  await runtime.tick()
  assert jobs.await_count == 4
  runtime.signal("lexical")
  now += 45
  runtime.signal("lexical")
  now += 15
  await runtime.tick()
  assert lexical.await_count == semantic.await_count == 4


@pytest.mark.database
async def test_cron_revalidates_current_minute_and_jobs_get_deadlines(empty_graph):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE
  from inkcre_core.schemas.cron import CronForm
  from inkcre_core.persistence.job.uow import job_uow

  changes = []
  with watch_changes(CORE, changes.append):
    form = CronForm(
      schedule="* * * * *",
      job_type=LEXICAL_MAINTAIN_JOB_TYPE,
      job_parameters={},
      job_timeout_seconds=3600,
    )
    cron = await CronManager.create(form)
    assert cron.id is not None and changes == ["cron"]
    delay = await CronManager.check_and_plan()
    assert delay is not None and 0 < delay <= 60
    assert "jobs" in changes
    await CronManager.check_and_plan()
    async with job_uow() as uow:
      ((job_id, _, _),) = await uow.jobs.pending([LEXICAL_MAINTAIN_JOB_TYPE], [])
      assert job_id
      assert await uow.jobs.claim(job_id)
    async with job_uow() as uow:
      remaining = await uow.jobs.next_timeout_seconds()
      assert remaining and 3500 < remaining <= 3600
    await CronManager.delete(cron.id)
    assert await CronManager.check_and_plan() is None


@pytest.mark.database
async def test_job_created_in_graph_wakes_worker_only_after_outer_commit(empty_graph):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE

  reasons = []
  with watch_changes(CORE, reasons.append):
    with pytest.raises(ValueError):
      async with graph_uow(admit_jobs=True) as graph:
        assert graph.job_admission
        await JobManager.create_in_uow(
          LEXICAL_MAINTAIN_JOB_TYPE, {}, uow=graph.job_admission
        )
        raise ValueError
    assert not reasons
    async with graph_uow(admit_jobs=True) as graph:
      assert graph.job_admission
      await JobManager.create_in_uow(LEXICAL_MAINTAIN_JOB_TYPE, {}, uow=graph.job_admission)
      assert not reasons
    assert reasons == ["jobs"]


async def test_wakeup_during_scan_and_failure_retry(monkeypatch, caplog):
  now = 0.0
  runtime = DemandScheduler(
    settings.model_copy(
      update={
        "peer_lease_renew_interval_seconds": 0,
        "lexical_maintenance_interval_seconds": 0,
        "semantic_retrieval_maintenance_interval_seconds": 0,
      }
    ),
    clock=lambda: now,
  )
  peer = AsyncMock()
  lexical = AsyncMock()
  monkeypatch.setattr(PeerManager, "maintain_on_demand", peer)
  monkeypatch.setattr("app.demand.maintain_index", lexical)
  # A broken log destination cannot cancel the retry after a failed scan.
  monkeypatch.setattr(caplog.handler, "emit", Mock(side_effect=OSError))
  cron = AsyncMock(side_effect=[RuntimeError("unavailable"), None])
  monkeypatch.setattr(CronManager, "check_and_plan", cron)

  async def first():
    runtime.signal("jobs")
    return 120.0

  jobs = AsyncMock(side_effect=first)
  monkeypatch.setattr(JobManager, "check_and_plan", jobs)

  assert await runtime.tick() == 0
  jobs.side_effect = None
  jobs.return_value = None
  assert await runtime.tick() == 15
  assert jobs.await_count == 2
  now += 15
  assert await runtime.tick() == 1185
  assert cron.await_count == 2
  peer.assert_not_awaited()
  lexical.assert_not_awaited()


async def test_database_time_across_a_dst_fold(monkeypatch):
  from zoneinfo import ZoneInfo
  from contextlib import asynccontextmanager
  from types import SimpleNamespace

  timezone = ZoneInfo("America/New_York")
  now = datetime.datetime(2026, 11, 1, 5, 55, tzinfo=datetime.UTC)

  @asynccontextmanager
  async def uow():
    yield SimpleNamespace(
      crons=SimpleNamespace(
        schedules=AsyncMock(return_value=("0 2 * * *",)),
        database_now=AsyncMock(return_value=now),
      )
    )

  monkeypatch.setattr(CronManager, "_timezone", AsyncMock(return_value=timezone))
  monkeypatch.setattr("inkcre_core.business.cron.cron_uow", uow)
  assert await CronManager.check_and_plan() == 65 * 60


@pytest.mark.database
async def test_idle_worker_uses_local_business_reads_hints_and_deadlines(
  monkeypatch, empty_graph, job_execution
):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE
  from inkcre_core.business.info_base.resolver import register_core_resolvers
  from inkcre_core.libs.obsrv.backends import PostgreSQLBackend
  from inkcre_core.libs.obsrv.records import ObservationQuery
  from inkcre_core.persistence.info_base.uow import graph_read_uow
  from inkcre_core.schemas.job import JobStatus
  from inkcre_core import Core

  register_core_resolvers()
  now = 0.0
  runtime = DemandScheduler(
    settings.model_copy(
      update={
        "peer_lease_renew_interval_seconds": 0,
        "lexical_maintenance_interval_seconds": 0,
        "semantic_retrieval_maintenance_interval_seconds": 0,
      }
    ),
    clock=lambda: now,
  )
  # Another Core can borrow our pool without signalling our worker.
  other = Core(CORE.engine)
  original = runtime.tick
  settled = asyncio.Queue()

  async def observe():
    delay = await original()
    if delay > 0 and not runtime.changed.is_set():
      settled.put_nowait(delay)
    return delay

  monkeypatch.setattr(runtime, "tick", observe)

  task = asyncio.create_task(runtime.serve())
  try:
    assert await asyncio.wait_for(settled.get(), timeout=5) == 1200
    with other.bind():
      job = await JobManager.create(LEXICAL_MAINTAIN_JOB_TYPE, {})
    assert job.id
    assert not runtime.changed.is_set()
    now = 601.0
    backend = PostgreSQLBackend(CORE.sessions)
    until = datetime.datetime.now(datetime.timezone.utc)
    await backend.query(
      ObservationQuery(since=until - datetime.timedelta(minutes=1), until=until)
    )
    with other.bind():
      pending = await JobManager.get(job.id)
      assert pending and pending.status == JobStatus.PENDING
    assert runtime.recover == 1200 and not runtime.changed.is_set()

    async def finished(job_id):
      with other.bind():
        while (row := await JobManager.get(job_id)) and not row.status.terminal:
          await asyncio.sleep(0.01)
        assert row and row.status == JobStatus.FINISHED

    async with graph_read_uow() as graph:
      await graph.blocks.get(1)
    await asyncio.wait_for(finished(job.id), timeout=5)

    with other.bind():
      silent = await JobManager.create(LEXICAL_MAINTAIN_JOB_TYPE, {})
    assert silent.id
    now += 1200
    runtime.changed.set()
    await asyncio.wait_for(finished(silent.id), timeout=5)
    with other.bind():
      hinted = await JobManager.create(LEXICAL_MAINTAIN_JOB_TYPE, {})
    assert hinted.id
    runtime.wake()
    await asyncio.wait_for(finished(hinted.id), timeout=5)
    local = await JobManager.create(LEXICAL_MAINTAIN_JOB_TYPE, {})
    assert local.id
    await asyncio.wait_for(finished(local.id), timeout=5)
  finally:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await other.aclose()
  assert task.cancelled()


def test_only_authenticated_peers_can_wake_the_scheduler(monkeypatch):
  from fastapi.testclient import TestClient

  from inkcre_core.auth import create_peer_jwt
  from app.runtime import RuntimeStatus, RuntimePhase
  import run

  status = RuntimeStatus()
  status.set(RuntimePhase.READY, "ready")
  monkeypatch.setattr(run, "RUNTIME_STATUS", status)
  worker = DemandScheduler(settings)
  worker.recover += 1200
  monkeypatch.setattr(run.api_app.state, "demand_scheduler", worker, raising=False)
  client = TestClient(run.api_app)
  url = "/peers/self/wake"
  assert client.post(url).status_code == 401
  assert not worker.changed.is_set()
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  response = client.post(url, headers=headers)
  assert response.status_code == 204 and not response.content
  assert worker.changed.is_set() and worker.recover <= worker.clock()
  monkeypatch.setattr(run.api_app.state, "demand_scheduler", None)
  assert client.post(url, headers=headers).status_code == 204


async def test_cooperating_peers_resume_periodic_discovery_until_their_leases_expire(
  monkeypatch,
):
  now = 0.0
  worker = DemandScheduler(settings, clock=lambda: now)
  active = AsyncMock(side_effect=[True, True, False])
  monkeypatch.setattr(PeerManager, "maintain_on_demand", active)
  job = AsyncMock(return_value=None)
  cron = AsyncMock(return_value=None)
  semantic = AsyncMock(return_value=None)
  monkeypatch.setattr("app.demand.maintain_semantic_index", semantic)
  lexical = AsyncMock(return_value=None)
  monkeypatch.setattr(JobManager, "check_and_plan", job)
  monkeypatch.setattr(CronManager, "check_and_plan", cron)
  monkeypatch.setattr("app.demand.maintain_index", lexical)

  await worker.tick()
  assert await worker.tick() == 30
  now = 30.0
  assert await worker.tick() == 30
  assert job.await_count >= 2 and cron.await_count >= 2
  now = 60.0
  await worker.tick()
  assert lexical.await_count == 2
  now = 120.0
  assert await worker.tick() == 1080
  assert active.await_count == 3
