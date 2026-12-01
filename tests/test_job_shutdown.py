"""Exercise Job lifecycle races at repository and handler boundaries."""

import asyncio
from contextlib import asynccontextmanager
from contextvars import copy_context
from types import SimpleNamespace

import pydantic
import pytest

from inkcre_core import Core
from inkcre_core.business import job as job_business
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.schemas.job import JobModel, JobStatus


JOB_ID = 42
JOB_TYPE = "test.shutdown@1"


class Gate:
  def __init__(self):
    self.entered = asyncio.Event()
    self.release = asyncio.Event()
    self.calls = 0
    self.release.set()

  async def wait(self):
    self.calls += 1
    self.entered.set()
    await self.release.wait()

  async def reached(self):
    await asyncio.wait_for(self.entered.wait(), 2)


class JobStore:
  """Expose committed status independently of the transaction's return."""

  def __init__(self):
    self.row = JobModel(
      id=JOB_ID, type=JOB_TYPE, parameters={"value": 1}, timeout_seconds=60
    )
    self.discovery = Gate()
    self.claim_commit = Gate()
    self.close_commit = Gate()
    self.get_calls = 0
    self.close_statuses = []

  @asynccontextmanager
  async def uow(self):
    claim = None
    terminal = None

    async def get(job_id):
      assert job_id == JOB_ID
      self.get_calls += 1
      return self.row.model_copy()

    async def pending_ids(handled_types):
      assert set(handled_types) == {JOB_TYPE}
      ids = [JOB_ID] if self.row.status == JobStatus.PENDING else []
      await self.discovery.wait()
      return ids

    async def claim_job(job_id):
      nonlocal claim
      assert job_id == JOB_ID
      if self.row.status == JobStatus.PENDING:
        claim = self.row.model_copy(update={"status": JobStatus.RUNNING})
      return claim

    async def close(job, status):
      nonlocal terminal
      assert job.id == JOB_ID
      assert self.row.status == JobStatus.RUNNING
      self.close_statuses.append(status)
      terminal = job.model_copy(update={"status": status})
      return True

    async def abort_requests(ids):
      return list(ids)

    async def expire_overdue():
      return 0

    yield SimpleNamespace(
      jobs=SimpleNamespace(
        get=get,
        pending_ids=pending_ids,
        claim=claim_job,
        close=close,
        abort_requests=abort_requests,
        expire_overdue=expire_overdue,
      )
    )
    if claim is not None:
      self.row = claim.model_copy()
      await self.claim_commit.wait()
    if terminal is not None:
      await self.close_commit.wait()
      self.row = terminal


@pytest.fixture
def job_runtime(async_runner, monkeypatch):
  core = Core("postgresql+psycopg://test:test@127.0.0.1:1/test")
  store = JobStore()
  eligibility = Gate()
  handler = Gate()

  class Parameters(pydantic.BaseModel):
    value: int

  monkeypatch.setattr(JobManager, "_handlers", {})

  class Handler(
    JobHandler[Parameters],
    job_type=JOB_TYPE,
    description="Shutdown regression probe",
    parameters_model=Parameters,
    default_timeout_seconds=60,
  ):
    @classmethod
    async def can_handle(cls, parameters):
      await eligibility.wait()
      return parameters.value > 0

    @classmethod
    async def handle(cls, job, parameters):
      await handler.wait()

  monkeypatch.setattr(job_business, "job_uow", store.uow)
  with core.bind():
    JobManager.start()
    try:
      yield store, eligibility, handler
    finally:
      for gate in (
        store.discovery,
        store.claim_commit,
        store.close_commit,
        eligibility,
        handler,
      ):
        gate.release.set()
      async_runner.run(core.aclose(), context=copy_context())


async def start_shutdown():
  entered = asyncio.Event()

  async def shutdown():
    entered.set()
    await JobManager.shutdown()

  stopping = asyncio.create_task(shutdown())
  await entered.wait()
  return stopping


def test_check_and_direct_run_execute_job_once(async_runner, job_runtime):
  store, eligibility, handler = job_runtime
  eligibility.release.clear()

  async def run():
    await JobManager.check()
    await eligibility.reached()
    direct = asyncio.create_task(JobManager.run(JOB_ID))
    await asyncio.sleep(0)
    eligibility.release.set()
    assert not await direct
    await handler.reached()
    assert store.row.status == JobStatus.FINISHED
    assert eligibility.calls == handler.calls == 1
    assert store.close_statuses == [JobStatus.FINISHED]

  async_runner.run(run(), context=copy_context())


@pytest.mark.parametrize("scheduled", [False, True], ids=["direct", "scheduled"])
@pytest.mark.parametrize("invalid", [False, True], ids=["valid", "invalid"])
def test_shutdown_after_claim_commit_drains_to_terminal(
  async_runner, job_runtime, scheduled, invalid
):
  store, _, handler = job_runtime
  store.claim_commit.release.clear()
  if invalid:
    store.row.parameters = {"value": "invalid"}

  async def run():
    direct = None
    if scheduled:
      await JobManager.check()
    else:
      direct = asyncio.create_task(JobManager.run(JOB_ID))
    await store.claim_commit.reached()
    assert store.row.status == JobStatus.RUNNING
    try:
      stopping = await start_shutdown()
      assert not stopping.done()
    finally:
      store.claim_commit.release.set()
    await asyncio.wait_for(stopping, 2)
    if direct is not None:
      assert await asyncio.wait_for(direct, 2)
    assert handler.calls == 0
    if invalid:
      assert store.close_statuses == [JobStatus.FAILED]
      assert store.row.status == JobStatus.FAILED
      assert "value" in store.row.state["error"]
    else:
      assert store.close_statuses == [JobStatus.ABORTED]
      assert store.row.status == JobStatus.ABORTED

  async_runner.run(run(), context=copy_context())


@pytest.mark.parametrize(
  "abort_before_shutdown", [False, True], ids=["shutdown", "abort-request"]
)
def test_repeated_shutdown_drains_handler_and_terminal_write(
  async_runner, job_runtime, abort_before_shutdown
):
  store, _, handler = job_runtime
  handler.release.clear()
  store.close_commit.release.clear()

  async def run():
    await JobManager.check()
    await handler.reached()
    if abort_before_shutdown:
      await JobManager.check_abort_requests()
      await store.close_commit.reached()
    try:
      first = await start_shutdown()
      await store.close_commit.reached()
      second = await start_shutdown()
      await JobManager.check_abort_requests()
      assert not first.done()
      assert not second.done()
      assert store.row.status == JobStatus.RUNNING
    finally:
      store.close_commit.release.set()
    await asyncio.wait_for(asyncio.gather(first, second), 2)
    assert handler.calls == 1
    assert store.close_statuses == [JobStatus.ABORTED]
    assert store.row.status == JobStatus.ABORTED

  async_runner.run(run(), context=copy_context())


def test_shutdown_does_not_cancel_in_progress_successful_close(async_runner, job_runtime):
  store, _, handler = job_runtime
  store.close_commit.release.clear()

  async def run():
    await JobManager.check()
    await store.close_commit.reached()
    try:
      stopping = await start_shutdown()
      assert not stopping.done()
      assert store.row.status == JobStatus.RUNNING
    finally:
      store.close_commit.release.set()
    await asyncio.wait_for(stopping, 2)
    assert handler.calls == 1
    assert store.close_statuses == [JobStatus.FINISHED]
    assert store.row.status == JobStatus.FINISHED

  async_runner.run(run(), context=copy_context())


def test_check_discovery_result_arriving_after_shutdown_does_not_schedule(
  async_runner, job_runtime
):
  store, _, handler = job_runtime
  store.discovery.release.clear()

  async def run():
    loop = asyncio.get_running_loop()
    tasks_spawned_by_check = []

    def track_tasks(loop, coroutine, **kwargs):
      task = asyncio.Task(coroutine, loop=loop, **kwargs)
      if asyncio.current_task() is checking:
        tasks_spawned_by_check.append(task)
      return task

    checking = asyncio.create_task(JobManager.check())
    await store.discovery.reached()
    loop.set_task_factory(track_tasks)
    try:
      await asyncio.wait_for(JobManager.shutdown(), 2)
      store.discovery.release.set()
      await asyncio.wait_for(checking, 2)
    finally:
      loop.set_task_factory(None)
      store.discovery.release.set()
    assert not tasks_spawned_by_check
    assert store.get_calls == 0
    assert handler.calls == 0
    assert store.row.status == JobStatus.PENDING

  async_runner.run(run(), context=copy_context())


def test_registered_type_may_decline_local_execution(async_runner, job_runtime):
  store, eligibility, handler = job_runtime
  store.row.parameters = {"value": 0}

  async def run():
    await JobManager.check()
    await eligibility.reached()
    await JobManager.shutdown()
    assert store.row.status == JobStatus.PENDING
    assert store.claim_commit.calls == handler.calls == 0

  async_runner.run(run(), context=copy_context())


@pytest.mark.parametrize("during", ["claim_commit", "close_commit"])
def test_direct_caller_cancel_during_write_propagates_after_drain(
  async_runner, job_runtime, during
):
  store, _, handler = job_runtime
  gate = getattr(store, during)
  gate.release.clear()

  async def run():
    direct = asyncio.create_task(JobManager.run(JOB_ID))
    await gate.reached()
    direct.cancel()
    # Let the cancellation reach the waiting caller before releasing the write.
    await asyncio.sleep(0)
    assert not direct.done()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
      await direct
    if during == "claim_commit":
      assert store.row.status == JobStatus.ABORTED
      assert handler.calls == 0
    else:
      assert store.row.status == JobStatus.FINISHED
      assert handler.calls == 1

  async_runner.run(run(), context=copy_context())


def test_shutdown_during_handler_timeout_cleanup_preserves_deadline(
  async_runner, job_runtime, monkeypatch
):
  store, _, _ = job_runtime
  store.row.timeout_seconds = 1
  cleanup = Gate()
  cleanup.release.clear()

  async def handle(job, parameters):
    try:
      await asyncio.Event().wait()
    finally:
      await cleanup.wait()

  monkeypatch.setattr(JobManager._handlers[JOB_TYPE], "handle", staticmethod(handle))

  async def run():
    await JobManager.check()
    await asyncio.wait_for(cleanup.entered.wait(), 5)
    stopping = await start_shutdown()
    cleanup.release.set()
    await asyncio.wait_for(stopping, 2)
    assert store.close_statuses == [JobStatus.TIMED_OUT]
    assert store.row.status == JobStatus.TIMED_OUT

  async_runner.run(run(), context=copy_context())
