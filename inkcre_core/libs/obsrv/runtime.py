import asyncio
from contextvars import ContextVar
from collections.abc import Mapping
from datetime import datetime, timezone
import logging
import uuid
from queue import Empty, Full, Queue
from threading import Lock
from typing import Any

from opentelemetry import trace

from .backends import ObservationBackend, ObservabilityUnavailable
from .log_record import TRACE_ID, SPAN_ID, ENABLE_LOG_BACKEND, adapt_log_record
from .records import (
  BackendName,
  RecordKind,
  ObservationQuery,
  ObservationRecord,
  ObservationPage,
  ObservationStatus,
)

JOB_ID: ContextVar[int | None] = ContextVar("job_id", default=None)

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
    "inkcre.validation.count",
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
    "inkcre.peer.outcome",
    "error.type",
    "inkcre.failure.category",
    "inkcre.upstream.status",
    "inkcre.upstream.request_id",
    "inkcre.job.failed",
    "inkcre.ai.provider.id",
    "inkcre.ai.dialect",
    "inkcre.ai.purpose",
    "inkcre.ai.inputs",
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
    "gen_ai.response.finish_reasons",
    "gen_ai.request.stream",
    "gen_ai.response.time_to_first_chunk",
    "gen_ai.usage.cache_read.input_tokens",
    "gen_ai.usage.reasoning.output_tokens",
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
    self.queue: Queue[ObservationRecord] = Queue(maxsize=1024)
    self._lock = Lock()
    self.dropped = 0
    self._closed = False
    self.requests_in_flight = 0
    self._queries = 0
    self._accepting = False
    self._task: asyncio.Task | None = None

  def start(self) -> None:
    if self._closed or self._task is not None:
      raise RuntimeError("Observability runtime is closed or already started")
    if self.backend is not None:
      self._accepting = True
      self._task = asyncio.create_task(self._write(), name="observability-writer")

  def status(self) -> ObservationStatus:
    return ObservationStatus(
      backend=self.selected,
      configured=self.backend is not None,
      recording=self._accepting,
      queryable=self.backend is not None and not self._closed,
      dropped=self.dropped,
      error=self.error,
    )

  def emit(self, record: ObservationRecord) -> bool:
    if not self._accepting:
      self.dropped += 1
      return False
    attributes = {**record.attributes}
    if "inkcre.peer.id" not in attributes and len(attributes) == 64:
      self.dropped += 1
      self.error = "No metadata capacity for the recording Peer identity"
      return False
    attributes.setdefault("inkcre.peer.id", self.peer_id)
    if self.selected == "loki" and not self.allow_external_content:
      allowed = _METADATA
      if (
        not self.caldav_conflict_privacy
        and record.kind == "event"
        and record.event_name == "caldav.conflict"
      ):
        allowed = allowed | {"inkcre.caldav.conflict.plaintext"}
      attributes = {key: value for key, value in attributes.items() if key in allowed}
      record = record.model_copy(
        update={
          "body": record.event_name
          if record.kind != "log" and record.event_name
          else "application.log",
          "attributes": attributes,
        }
      )
    else:
      record = record.model_copy(update={"attributes": attributes})
    with self._lock:
      if not self._accepting:
        self.dropped += 1
        return False
      try:
        self.queue.put_nowait(record)
      except Full:
        self.dropped += 1
        self.error = "Recording queue full; records were dropped"
        return False
    return True

  async def _write(self) -> None:
    assert self.backend is not None
    while self._accepting or not self.queue.empty():
      batch = []
      for _ in range(100):
        try:
          batch.append(self.queue.get_nowait())
        except Empty:
          break
      if not batch:
        await asyncio.sleep(0.1)
        continue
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
    self._closed = True
    with self._lock:
      self._accepting = False
    if self._task is not None:
      try:
        async with asyncio.timeout(5):
          await self._task
      except TimeoutError:
        self.error = "Recording drain timed out; pending records were dropped"
      finally:
        self._task = None
    while not self.queue.empty():
      self.queue.get_nowait()
      self.dropped += 1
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
        attributes={
          key: list(value) if isinstance(value, tuple) else value
          for key, value in attributes.items()
        },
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
      adapted = adapt_log_record(record)
      if (job := JOB_ID.get()) is not None:
        adapted.attributes.setdefault("inkcre.job.id", job)
      runtime.emit(
        ObservationRecord(
          id=str(uuid.uuid4()),
          timestamp=datetime.fromtimestamp(record.created, timezone.utc),
          kind="log",
          event_name=None,
          severity_number=adapted.severity_number,
          severity_text=adapted.severity_text,
          body=adapted.body,
          trace_id=adapted.trace_id,
          span_id=adapted.span_id,
          attributes=adapted.attributes,
        )
      )
    except Exception:
      runtime.dropped += 1
      runtime.error = "Application log could not be adapted"
