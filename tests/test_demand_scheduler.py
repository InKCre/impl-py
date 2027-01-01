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
def test_only_committed_graph_mutations_signal_work(async_runner):
  async def scenario():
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

  async_runner.run(scenario())


def test_scheduler_uses_clock_and_does_not_extend_recovery_on_reads(monkeypatch):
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

  async def scenario():
    nonlocal now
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

  asyncio.run(scenario())


@pytest.mark.database
def test_cron_revalidates_current_minute_and_jobs_get_deadlines(async_runner):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE
  from inkcre_core.schemas.cron import CronForm
  from inkcre_core.persistence.job.uow import job_uow
  from inkcre_core.schemas.job import JobModel

  async def scenario():
    await JobManager.sync_job_types()
    async with CORE.sessions.begin() as db:
      await db.execute(sqlalchemy.text("TRUNCATE inkcre.jobs, inkcre.crons CASCADE"))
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
        (job,) = await uow.jobs.pending()
        assert job.id
        assert await uow.jobs.claim(job.id)
      async with job_uow() as uow:
        remaining = await uow.jobs.next_timeout_seconds()
        assert remaining and 3500 < remaining <= 3600
      await CronManager.delete(cron.id)
      assert await CronManager.check_and_plan() is None
      async with CORE.sessions.begin() as db:
        await db.execute(
          sqlalchemy.delete(JobModel).where(sqlmodel.col(JobModel.id) == job.id)
        )

  async_runner.run(scenario())


@pytest.mark.database
def test_job_created_in_graph_wakes_worker_only_after_outer_commit(async_runner):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE
  from inkcre_core.schemas.job import JobModel

  async def scenario():
    await JobManager.sync_job_types()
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
        job = await JobManager.create_in_uow(
          LEXICAL_MAINTAIN_JOB_TYPE, {}, uow=graph.job_admission
        )
        assert not reasons
      assert reasons == ["jobs"]
      async with CORE.sessions.begin() as db:
        await db.execute(
          sqlalchemy.delete(JobModel).where(sqlmodel.col(JobModel.id) == job.id)
        )

  async_runner.run(scenario())


def test_wakeup_during_scan_and_failure_retry(monkeypatch):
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
  cron = AsyncMock(side_effect=[RuntimeError("unavailable"), None])
  monkeypatch.setattr(CronManager, "check_and_plan", cron)

  async def first():
    runtime.signal("jobs")
    return 120.0

  jobs = AsyncMock(side_effect=first)
  monkeypatch.setattr(JobManager, "check_and_plan", jobs)

  async def scenario():
    nonlocal now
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

  asyncio.run(scenario())


def test_database_time_across_a_dst_fold(monkeypatch):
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
  assert asyncio.run(CronManager.check_and_plan()) == 65 * 60


@pytest.mark.database
def test_sleeping_worker_discovers_a_second_connection_and_drains(
  monkeypatch, async_runner, job_execution
):
  from inkcre_core.business.lexical_retrieval.job import LEXICAL_MAINTAIN_JOB_TYPE
  from inkcre_core.business.info_base.resolver import register_core_resolvers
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
  other = Core(settings.database_url)
  original = runtime.tick
  settled = asyncio.Queue()

  async def observe():
    delay = await original()
    if delay > 0 and not runtime.changed.is_set():
      settled.put_nowait(delay)
    return delay

  monkeypatch.setattr(runtime, "tick", observe)

  async def scenario():
    nonlocal now
    await JobManager.sync_job_types()
    async with CORE.sessions.begin() as db:
      await db.execute(sqlalchemy.text("TRUNCATE inkcre.jobs, inkcre.crons CASCADE"))
    task = asyncio.create_task(runtime.serve())
    try:
      assert await asyncio.wait_for(settled.get(), timeout=5) == 1200
      with other.bind():
        job = await JobManager.create(LEXICAL_MAINTAIN_JOB_TYPE, {})
      assert job.id
      assert not runtime.changed.is_set()
      now = 1200.0
      runtime.changed.set()

      async def finished(job_id):
        while (row := await JobManager.get(job_id)) and not row.status.terminal:
          await asyncio.sleep(0.01)
        assert row and row.status == JobStatus.FINISHED

      await asyncio.wait_for(finished(job.id), timeout=5)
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

  async_runner.run(scenario())


@pytest.mark.database
def test_active_remote_peer_retains_renewal(async_runner, monkeypatch):
  import uuid
  from dataclasses import replace
  from inkcre_core.schemas.peer import PeerModel
  from inkcre_core import Core

  local, remote = uuid.uuid4(), uuid.uuid4()
  monkeypatch.setattr(CORE, "options", replace(CORE.options, peer_id=local))
  extra = Core(settings.database_url, options=replace(CORE.options, peer_id=remote))

  async def scenario():
    try:
      await PeerManager.register_self()
      with extra.bind():
        await PeerManager.register_self()
        await PeerManager.refresh_self(90)
      assert await PeerManager.maintain_on_demand(90)
      with extra.bind():
        await PeerManager.clear_self_lease()
      async with CORE.sessions.begin() as db:
        await db.execute(
          sqlalchemy.delete(PeerModel).where(
            sqlmodel.col(PeerModel.id).in_([local, remote])
          )
        )
    finally:
      await extra.aclose()

  async_runner.run(scenario())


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


def test_cooperating_peers_resume_periodic_discovery_until_their_leases_expire(monkeypatch):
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

  async def scenario():
    nonlocal now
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

  asyncio.run(scenario())


@pytest.mark.database
def test_automatic_index_capacity_rechecks_before_admission(async_runner, monkeypatch):
  from app import demand
  from inkcre_core.persistence.job.repository import JobRepository

  warn = Mock()
  monkeypatch.setattr(demand._LOG, "warning", warn)
  lexical = AsyncMock(return_value=60)
  semantic = AsyncMock(return_value=True)
  monkeypatch.setattr(demand, "maintain_index", lexical)
  monkeypatch.setattr(demand, "schedule_automatic_semantic_maintenance", semantic)

  async def scenario():
    limited = settings.model_copy(update={"automatic_index_database_limit_bytes": 1})
    assert await demand.maintain_lexical_index(limited) is None
    assert await demand.maintain_semantic_index(limited) is None
    assert [call.args[1] for call in warn.call_args_list] == ["lexical", "semantic"]
    for call in warn.call_args_list:
      message = call.args[0] % call.args[1:]
      assert "limit_bytes=1, read_only=False" in message
    probe = AsyncMock(side_effect=[(1, False), (0, True), (0, False), (0, False)])
    monkeypatch.setattr(JobRepository, "database_capacity", probe)
    assert await demand.maintain_lexical_index(limited) is None
    assert await demand.maintain_semantic_index(limited) is None
    lexical.assert_not_awaited()
    semantic.assert_not_awaited()
    await demand.maintain_lexical_index(limited)
    await demand.maintain_semantic_index(limited)
    lexical.assert_awaited_once()
    semantic.assert_awaited_once()
    unlimited = settings.model_copy(update={"automatic_index_database_limit_bytes": None})
    await demand.maintain_lexical_index(unlimited)
    await demand.maintain_semantic_index(unlimited)
    assert probe.await_count == 4

  async_runner.run(scenario())
