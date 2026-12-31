import asyncio
from collections import deque
from collections.abc import Mapping
from contextvars import Context
from datetime import timezone
import logging
from threading import Lock
from typing import Any

from opentelemetry import trace

from .backends import ObservationBackend, ObservabilityUnavailable
from .log_record import TRACE_ID, SPAN_ID, ENABLE_LOG_BACKEND, log_fields
from .records import (
  BackendName,
  RecordKind,
  ObservationQuery,
  ObservationRecord,
  ObservationPage,
  ObservationStatus,
)

_METADATA = frozenset(
  {
    "inkcre.peer.id",
    "inkcre.job.id",
    "inkcre.job.status",
    "inkcre.cron.id",
    "inkcre.caldav.client",
    "inkcre.caldav.path_key",
    "inkcre.caldav.report",
    "inkcre.caldav.cache_hits",
    "inkcre.caldav.cache_misses",
    "inkcre.caldav.sync",
    "inkcre.caldav.sync.request_token_key",
    "inkcre.caldav.sync.rejection_reason",
    "inkcre.caldav.sync.returned_tokens",
    "inkcre.caldav.sync.returned_tokens_limited",
    "inkcre.caldav.delivered_versions",
    "inkcre.caldav.versions_limited",
    "inkcre.caldav.version",
    "inkcre.caldav.if_match",
    "inkcre.caldav.put.changed_fields",
    "inkcre.caldav.put.etag_returned",
    "inkcre.caldav.conflict.request_version",
    "inkcre.caldav.conflict.schedule_fields",
    "inkcre.caldav.conflict.description_change",
    "inkcre.caldav.conflict.current_completed_at",
    "inkcre.caldav.conflict.snapshot",
    "inkcre.caldav.conflict.jwe",
    "inkcre.caldav.conflict.condition",
    "inkcre.caldav.conflict.current_version",
    "inkcre.caldav.conflict.current_completed",
    "inkcre.caldav.conflict.request_completed",
    "inkcre.caldav.conflict.request_completed_at",
    "inkcre.caldav.conflict.differing_fields",
    "inkcre.operation",
    "inkcre.outcome",
    "inkcre.thread.id",
    "inkcre.agent.id",
    "inkcre.tool.id",
    "inkcre.sink.id",
    "inkcre.request.id",
    "inkcre.database.received_bytes",
    "inkcre.database.functions",
    "inkcre.database.omitted_functions",
    "inkcre.database.incomplete",
    "inkcre.mcp.batch_size",
    "inkcre.mcp.result_count",
    "inkcre.mcp.error_count",
    "inkcre.mail.connect_ms",
    "inkcre.mail.login_ms",
    "inkcre.mail.folders_ms",
    "inkcre.mail.select_ms",
    "inkcre.mail.text_ms",
    "inkcre.mail.probe_ms",
    "inkcre.mail.headers_ms",
    "inkcre.mail.fetch_ms",
    "inkcre.mail.fallback",
    "inkcre.mail.text_count",
    "inkcre.mail.probe_count",
    "inkcre.mail.mode",
    "inkcre.mail.candidate_count",
    "inkcre.mail.limit",
    "inkcre.mail.checked_count",
    "inkcre.mail.hit_count",
    "inkcre.mail.continuation",
    "inkcre.mail.has_more",
    "inkcre.mcp.next_page_count",
    "inkcre.mcp.client",
    "inkcre.mcp.protocol",
    "inkcre.mcp.method",
    "inkcre.mcp.stage",
    "inkcre.mcp.error_code",
    "inkcre.mcp.failures",
    "inkcre.mcp.source_count",
    "inkcre.mcp.source_hit_count",
    "inkcre.mcp.partial_count",
    "inkcre.mcp.label_count",
    "inkcre.mcp.total",
    "inkcre.mcp.missing_count",
    "inkcre.mcp.stale_count",
    "inkcre.tool_call.id",
    "inkcre.resolver.id",
    "inkcre.block.id",
    "inkcre.relation.id",
    "inkcre.retrieval.profile",
    "inkcre.peer.target_id",
    "error.type",
    "reason",
    "outcome",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "operation",
    "job_id",
    "gen_ai.operation.name",
    "gen_ai.provider.name",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "http.request.method",
    "http.response.status_code",
    "http.route",
    "gen_ai.conversation.id",
    "gen_ai.tool.name",
    "inkcre.agent.model_call",
    "inkcre.agent.model_calls",
    "inkcre.agent.outcome",
    "inkcre.agent.tool_call.id_hash",
    "inkcre.agent.turn",
    "inkcre.ai.model.id",
    "inkcre.ai.usage.input.source",
    "inkcre.ai.usage.output.source",
    "inkcre.entity.block_ids",
    "inkcre.entity.read",
    "inkcre.entity.read.count",
    "inkcre.entity.read.kind",
    "inkcre.entity.relation_ids",
    "inkcre.retrieval.candidate_count",
    "inkcre.retrieval.candidates",
    "inkcre.retrieval.method",
  }
)


def current_observability() -> "ObservationRuntime | None":
  from inkcre_core.context import _CURRENT

  core = _CURRENT.get(None)
  return core.observability if core is not None else None


class ObservationRuntime:
  def __init__(
    self,
    backend: ObservationBackend | None,
    *,
    selected: BackendName,
    peer_id: str,
    error: str | None = None,
    allow_external_content: bool = False,
  ):
    self.backend = backend
    self.selected = selected
    self.peer_id = peer_id
    self.error = error
    self.allow_external_content = allow_external_content
    self.caldav_conflict_privacy = True
    self._pending: deque[ObservationRecord] = deque(maxlen=1024)
    self._ready = asyncio.Event()
    self._next_batch = 0.0
    self._lock = Lock()
    self.dropped = 0
    self._closed = False
    self.requests_in_flight = 0
    self._queries = 0
    self._task: asyncio.Task[None] | None = None

  def start(self) -> None:
    if self._closed or self._task is not None:
      raise RuntimeError("Observability runtime is closed or already started")
    if self.backend is not None:
      self._task = asyncio.create_task(self._write(), name="observability-writer")

  def status(self) -> ObservationStatus:
    return ObservationStatus(
      backend=self.selected,
      configured=self.backend is not None,
      recording=self._task is not None and not self._closed,
      queryable=self.backend is not None and not self._closed,
      dropped=self.dropped,
      error=self.error,
    )

  def emit(self, record: ObservationRecord) -> bool:
    with self._lock:
      if self._closed or self._task is None:
        self.dropped += 1
        return False
      attributes = record.attributes.copy()
      attributes.setdefault("inkcre.peer.id", self.peer_id)
      if len(attributes) > 64:
        self.dropped += 1
        self.error = "No metadata capacity for the recording Peer identity"
        return False
      if len(self._pending) == self._pending.maxlen:
        self.dropped += 1
        self.error = "Recording queue full; records were dropped"
        return False
      body = record.body
      if self.selected == "loki" and not self.allow_external_content:
        allowed = _METADATA
        if (
          not self.caldav_conflict_privacy
          and record.kind == "event"
          and record.event_name == "caldav.conflict"
        ):
          allowed = allowed | {"inkcre.caldav.conflict.plaintext"}
        attributes = {key: value for key, value in attributes.items() if key in allowed}
        body = (
          record.event_name
          if record.kind != "log" and record.event_name
          else "application.log"
        )
      record = record.model_copy(update={"body": body, "attributes": attributes})
      if not self._pending:
        # Wake once per idle period. Keep batching successive writes for 100 ms.
        loop = self._task.get_loop()
        loop.call_soon_threadsafe(
          loop.call_at, self._next_batch, self._ready.set, context=Context()
        )
      self._pending.append(record)
      return True

  async def _write(self) -> None:
    assert self.backend is not None
    loop = asyncio.get_running_loop()
    while True:
      await self._ready.wait()
      with self._lock:
        if not self._pending:  # Close woke an idle writer.
          return
        batch = [self._pending.popleft() for _ in range(min(100, len(self._pending)))]
        if not self._pending and not self._closed:
          self._ready.clear()
          self._next_batch = loop.time() + 0.1
      try:
        await self.backend.write(batch)
      except Exception:
        self.dropped += len(batch)
        self.error = "Selected backend write failed; records were dropped"

  async def query(self, query: ObservationQuery) -> ObservationPage:
    if self._closed or self.backend is None:
      raise ObservabilityUnavailable("Selected observability backend is not configured")
    if self._queries >= 4:
      raise ObservabilityUnavailable("Observability query capacity reached")
    self._queries += 1
    try:
      async with asyncio.timeout(10):
        return await self.backend.query(query)
    except Exception as error:
      self.error = "Selected backend query failed"
      raise ObservabilityUnavailable(self.error) from error
    finally:
      self._queries -= 1

  async def aclose(self) -> None:
    if self._closed:
      return
    with self._lock:
      self._closed = True
      self._ready.set()
    try:
      if self._task is not None:
        async with asyncio.timeout(5):
          (result,) = await asyncio.gather(self._task, return_exceptions=True)
          if isinstance(result, BaseException):
            self.error = "Recording worker stopped unexpectedly"
    except TimeoutError:
      self.error = "Recording drain timed out; pending records were dropped"
    finally:
      self._task = None
      self.dropped += len(self._pending)
      self._pending.clear()
      if self.backend is not None:
        try:
          async with asyncio.timeout(2):
            await self.backend.aclose()
        except Exception:
          self.error = "Selected backend shutdown did not complete"


def record_event(
  name: str, attributes: Mapping[str, Any], *, kind: RecordKind = "event"
) -> None:
  runtime = current_observability()
  if runtime is None:
    return
  span = trace.get_current_span().get_span_context()
  failure = attributes.get("outcome") in {"error", "timeout"} or attributes.get(
    "inkcre.job.status"
  ) in {
    "failed",
    "timed_out",
  }
  severity, severity_text = (17, "ERROR") if failure else (9, "INFO")
  if attributes.get("outcome") == "partial":
    severity, severity_text = 13, "WARN"
  try:
    runtime.emit(
      ObservationRecord(
        kind=kind,
        event_name=name,
        body=name,
        severity_number=severity,
        severity_text=severity_text,
        trace_id=f"{span.trace_id:032x}" if span.is_valid else TRACE_ID.get(),
        span_id=f"{span.span_id:016x}" if span.is_valid else SPAN_ID.get(),
        attributes=dict(attributes),
      )
    )
  except (ValueError, TypeError):
    runtime.dropped += 1
    runtime.error = "Invalid observation metadata was dropped"


class ObservationLogHandler(logging.Handler):
  """Resolve the caller's Core at emit time; never capture another instance's sink."""

  def emit(self, record: logging.LogRecord) -> None:
    runtime = current_observability()
    if runtime is None or not ENABLE_LOG_BACKEND.get():
      return
    try:
      runtime.emit(ObservationRecord.model_validate(log_fields(record, tz=timezone.utc)))
    except Exception:
      runtime.dropped += 1
      runtime.error = "Application log could not be adapted"
