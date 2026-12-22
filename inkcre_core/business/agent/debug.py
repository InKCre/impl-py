import asyncio
from collections import deque
from collections.abc import Callable
from contextvars import copy_context
import datetime
from functools import partial
from threading import Lock
import traceback
import json
import uuid

import pydantic

from inkcre_core.context import current_core
from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.libs.obsrv.telemetry import record_safely
from inkcre_core.schemas.ai import AssistantMessage


def _json_value(value: object) -> object:
  if isinstance(value, AssistantMessage):
    return value.model_dump(mode="python", exclude={"continuation"})
  if isinstance(value, pydantic.BaseModel):
    return value.model_dump(mode="python")
  if isinstance(value, bytes):
    return {"omitted_binary_bytes": len(value)}
  if isinstance(value, datetime.datetime | datetime.date):
    return value.isoformat()
  if isinstance(value, uuid.UUID):
    return str(value)
  raise TypeError(f"Unsupported Agent trace value: {type(value).__name__}")


def _emit(event: str, thread_id: str, payload: dict[str, object]) -> None:
  token = ENABLE_LOG_BACKEND.set(True)
  try:
    error = payload.get("error")
    if isinstance(error, Exception):
      payload.update(
        error_type=type(error).__name__,
        error=str(error),
        traceback="".join(traceback.format_exception(error)),
      )
    envelope = {
      "event": event,
      "thread_id": thread_id,
      "trace_id": TRACE_ID.get(),
      **payload,
    }
    get_logger().getChild("agent.debug").info(
      json.dumps(envelope, ensure_ascii=False, default=_json_value),
      extra={"event": event, "agent_thread_id": thread_id},
    )
  finally:
    ENABLE_LOG_BACKEND.reset(token)


class DebugWriter:
  """One bounded FIFO per Core. A slow debug destination never holds a turn open."""

  def __init__(self) -> None:
    self._pending: deque[Callable[[], None]] = deque()
    self._lock = Lock()
    self._worker: asyncio.Future[None] | None = None
    self.dropped = 0

  def submit(self, write: Callable[[], None]) -> None:
    with self._lock:
      if len(self._pending) >= 64:
        self.dropped += 1
        return
      if not self._pending:
        self._worker = asyncio.get_running_loop().run_in_executor(None, self._drain)
      self._pending.append(partial(copy_context().run, write))

  def _drain(self) -> None:
    while True:
      with self._lock:
        write = self._pending[0]
      record_safely(write)
      with self._lock:
        self._pending.popleft()
        if not self._pending:
          return

  async def flush(self) -> None:
    if self._worker is not None and not self._worker.done():
      await asyncio.wait((self._worker,), timeout=2)


def _submit(event: str, thread_id: uuid.UUID, payload: dict[str, object]) -> None:
  core = current_core()
  if not core.options.agent_debug:
    return
  if core.debug_writer is None:
    core.debug_writer = DebugWriter()
  core.debug_writer.submit(partial(_emit, event, str(thread_id), payload))


def trace(event: str, thread_id: uuid.UUID, **payload: object) -> None:
  record_safely(_submit, event, thread_id, payload)
