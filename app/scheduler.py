__all__ = ["scheduler", "with_trace_id", "schedule_interval", "scheduled_callback"]

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from app.demand import DemandScheduler
from app.settings import Settings

import apscheduler.schedulers.asyncio

from inkcre_core import Core, current_core
from inkcre_core.libs.obsrv.log_record import logging_scope
from inkcre_core.libs.obsrv.database_traffic import database_traffic_scope

scheduler = apscheduler.schedulers.asyncio.AsyncIOScheduler()

_service: Core | None = None
_running: set[asyncio.Task] = set()


def start_scheduler() -> None:
  global _service
  service = current_core()
  if not scheduler.running:
    scheduler.start()
  _service = service


def start_on_demand(settings: Settings) -> DemandScheduler:
  worker = DemandScheduler(settings)
  task = asyncio.create_task(worker.serve(), name="scheduler.demand")
  _running.add(task)
  task.add_done_callback(_running.discard)
  return worker


async def drain_scheduler() -> None:
  """Stop new callbacks and await cancellation cleanup before disposing resources."""
  global _service
  _service = None
  if scheduler.running:
    scheduler.pause()
  tasks = tuple(_running)
  for task in tasks:
    if not task.cancelling():
      task.cancel()
  await asyncio.gather(*tasks, return_exceptions=True)


def scheduled_callback[T, **P](
  trace_id: str, coro: Callable[P, Awaitable[T]], enable_backend: bool = True
) -> Callable[P, Awaitable[T | None]]:
  """Own admission, Core binding and draining for one scheduled callback."""

  async def wrapper(*args: P.args, **kwargs: P.kwargs) -> T | None:
    core = _service
    if core is None:
      return None
    task = asyncio.current_task()
    assert task is not None
    _running.add(task)
    try:
      with (
        core.bind(),
        logging_scope(trace_id, enable_backend=enable_backend),
        database_traffic_scope("runtime", trace_id),
      ):
        return await coro(*args, **kwargs)
    finally:
      _running.discard(task)

  return wrapper


# Keep the previously exported callback factory available.
with_trace_id = scheduled_callback


def schedule_interval(
  job_id: str,
  trace_id: str,
  callback: Callable[[], Awaitable[object]],
  seconds: int,
  *,
  immediate: bool = False,
) -> None:
  scheduler.add_job(
    scheduled_callback(trace_id, callback, enable_backend=False),
    "interval",
    seconds=seconds,
    id=job_id,
    replace_existing=True,
    **({"next_run_time": datetime.now(timezone.utc)} if immediate else {}),
  )
