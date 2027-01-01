"""Event-driven alternative to recurring database scans for an idle Core."""

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
import logging
import time

from sqlalchemy import event

from app.settings import Settings
from inkcre_core.business.cron import CronManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval.job import maintain_index
from inkcre_core.business.semantic_retrieval.job import (
  schedule_automatic_semantic_maintenance,
)
from inkcre_core.schemas.semantic_retrieval import EmbeddingMaintenanceOptions
from inkcre_core.business.peer import PeerManager
from inkcre_core.context import current_core
from inkcre_core.libs.obsrv.database_traffic import database_traffic_scope
from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID
from inkcre_core.persistence.changes import Work, watch_changes
from inkcre_core.persistence.job.uow import job_uow


_LOG = logging.getLogger(__name__)
_SCANNING = ContextVar("scheduler_scan", default=False)
_RECOVERY = 20 * 60
_OPERATIONS: dict[Work, str] = {
  "jobs": "JobManager.check",
  "cron": "CronManager.check",
  "lexical": "lexical.maintain_automatic",
  "semantic": "semantic.maintain_automatic",
  "peer": "PeerManager.refresh_self",
}


async def _index_paused(settings: Settings, work: Work) -> bool:
  limit = settings.automatic_index_database_limit_bytes
  if limit is None:
    return False
  async with job_uow() as uow:
    size, read_only = await uow.jobs.database_capacity()
  if not read_only and size < limit:
    return False
  _LOG.warning(
    "Automatic %s indexing paused (database_bytes=%d, limit_bytes=%d, read_only=%s)",
    work,
    size,
    limit,
    read_only,
  )
  return True


async def maintain_lexical_index(settings: Settings) -> float | None:
  if await _index_paused(settings, "lexical"):
    return None
  return await maintain_index(settings.lexical_maintenance_interval_seconds)


async def maintain_semantic_index(settings: Settings) -> float | None:
  if await _index_paused(settings, "semantic"):
    return None
  options = EmbeddingMaintenanceOptions(
    max_embeddings=settings.semantic_retrieval_maintenance_max_embeddings,
    batch_size=settings.semantic_retrieval_maintenance_batch_size,
    scan_page_size=settings.semantic_retrieval_maintenance_scan_page_size,
  )
  if await schedule_automatic_semantic_maintenance(options):
    return settings.semantic_retrieval_maintenance_interval_seconds
  return None


class DemandScheduler:
  def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic):
    self.clock = clock
    self.settings = settings
    self.changed = asyncio.Event()
    self.due: dict[Work, float] = {}
    self.recover = self.clock()
    self.renew_after = self.recover
    self.collaborating = False

  def _schedule(self, work: Work, when: float) -> None:
    if work not in self.due or when < self.due[work]:
      self.due[work] = when
      self.changed.set()

  def signal(self, work: Work) -> None:
    delay = 0
    if work == "lexical":
      self.signal("semantic")
      delay = self.settings.lexical_maintenance_interval_seconds
      if not delay:
        return
    if work == "semantic":
      delay = self.settings.semantic_retrieval_maintenance_interval_seconds
      if not delay:
        return
    self._schedule(work, self.clock() + delay)

  def wake(self) -> None:
    """Merge external notifications. Re-read authoritative state in the worker."""
    self.recover = self.clock()
    self.changed.set()

  def activity(self) -> None:
    """Piggyback recovery on actual use, without extending its hard deadline."""
    now = self.clock()
    if now >= self.recover - _RECOVERY / 2:
      self.wake()
    if self.settings.peer_lease_renew_interval_seconds and now >= self.renew_after:
      self._schedule("peer", now)

  async def _run(self, work: Work) -> float | None:
    if work == "semantic":
      return await maintain_semantic_index(self.settings)
    if work == "jobs":
      return await JobManager.check_and_plan()
    if work == "cron":
      return await CronManager.check_and_plan()
    if work == "lexical":
      return await maintain_lexical_index(self.settings)
    interval = self.settings.peer_lease_renew_interval_seconds
    self.renew_after = self.clock() + interval
    peers = await PeerManager.maintain_on_demand(self.settings.peer_lease_ttl_seconds)
    if peers and not self.collaborating:
      self.signal("jobs")
      self.signal("cron")
      self.signal("lexical")
    self.collaborating = peers
    if peers:
      return interval
    return None

  async def _dispatch(self, work: Work) -> None:
    operation = _OPERATIONS[work]
    started = self.clock()
    token = TRACE_ID.set(operation)
    backend = ENABLE_LOG_BACKEND.set(False)
    scanning = _SCANNING.set(True)
    try:
      with database_traffic_scope("runtime", operation):
        delay = await self._run(work)
      if self.collaborating and work != "peer":
        # Remote workers may write without a hint. Their existing traffic keeps
        # the database active, so retain ordinary discovery until they leave.
        interval = {
          "lexical": self.settings.lexical_maintenance_interval_seconds,
          "semantic": self.settings.semantic_retrieval_maintenance_interval_seconds,
        }.get(work, 30)
        delay = interval if delay is None else min(interval, delay)
      if delay is not None:
        self._schedule(work, max(started + delay, self.clock() + 0.1))
    except Exception:
      _LOG.exception("On-demand check failed, retrying %s", operation)
      self._schedule(work, self.clock() + 15)
    finally:
      _SCANNING.reset(scanning)
      ENABLE_LOG_BACKEND.reset(backend)
      TRACE_ID.reset(token)

  async def tick(self) -> float:
    now = self.clock()
    if now >= self.recover:
      self.recover = now + _RECOVERY
      self.due["jobs"] = self.due["cron"] = now
      if self.settings.semantic_retrieval_maintenance_interval_seconds:
        self.due["semantic"] = now
      if self.settings.lexical_maintenance_interval_seconds:
        self.due["lexical"] = now
      if self.settings.peer_lease_renew_interval_seconds:
        self.due["peer"] = now
    # Consume before awaiting: hints arriving during a scan belong to the next one.
    ready = [work for work, when in self.due.items() if when <= now]
    for work in ready:
      del self.due[work]
    await asyncio.gather(*(self._dispatch(work) for work in ready))
    return max(0.0, min([self.recover, *self.due.values()]) - self.clock())

  async def serve(self) -> None:
    core = current_core()
    engine = core.engine.sync_engine

    def checkout(*_args) -> None:
      if not _SCANNING.get():
        self.activity()

    with watch_changes(core, self.signal):
      event.listen(engine, "checkout", checkout)
      try:
        while True:
          self.changed.clear()
          delay = await self.tick()
          try:
            await asyncio.wait_for(self.changed.wait(), timeout=delay)
          except TimeoutError:
            pass
      finally:
        event.remove(engine, "checkout", checkout)
