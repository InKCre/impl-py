"""Run one Python retrieval turn in a process-local Monty pool."""

import ast
import asyncio
from collections.abc import Callable
from importlib.resources import files
import inspect
import logging
import os
import re
from typing import Any
from uuid import UUID, uuid4
import zlib

from pydantic import JsonValue, TypeAdapter, ValidationError
from pydantic_monty import (
  AsyncFunctionSnapshot,
  AsyncMonty,
  AsyncMontySession,
  AsyncNameLookupSnapshot,
  MontyClassProxy,
  MontyComplete,
  MontyCrashedError,
  MontyError,
  MontyRuntimeError,
  MontySyntaxError,
  MontyTypingError,
  ResourceLimits,
  __version__ as MONTY_VERSION,
)

from inkcre_core.persistence.retrieval_program.repository import SessionState, session_uow
from inkcre_core.schemas.retrieval import RetrievalItem
from inkcre_core.schemas.retrieval_program import (
  ProgramDiagnostic,
  ProgramError,
  RetrievalProgramRequest,
  RetrievalProgramResult,
  limit_error,
  script_api,
)

from .host import MAX_RESULTS, RetrievalHost

logger = logging.getLogger(__name__)
SCRIPT_NAME = "retrieval.py"
PRELUDE = files(__package__).joinpath("prelude.monty").read_text(encoding="utf-8")
FINALIZER = "inkcre_finish__"
STUB = script_api() + f"\ndef {FINALIZER}(result: object) -> object: ...\n"
REQUEST_SECONDS = 15.0
SESSION_VERSION = f"{MONTY_VERSION}:3"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
COMPRESSED_SNAPSHOT = b"InKCre-zlib\0"
MAX_OUTPUT_BYTES = 256 * 1024
LIMITS: ResourceLimits = {
  "max_memory": 8 * 1024 * 1024,
  "max_feed_duration_secs": 2.0,
  "max_turn_duration_secs": 0.5,
  # Collect unreachable cycles before their projection handles enter the dump.
  "gc_interval": 0,
}
JSON_VALUE = TypeAdapter(JsonValue)


class RetrievalPool:
  def __init__(self) -> None:
    self._lock = asyncio.Lock()
    self._pool: AsyncMonty | None = None

  async def get(self) -> AsyncMonty:
    async with self._lock:
      if self._pool is None:
        pool = AsyncMonty(
          max_processes=int(os.getenv("INKCRE_RETRIEVAL_MAX_PROCESSES", "2")),
          request_timeout=4.0,
          checkout_timeout=REQUEST_SECONDS,
        )
        await pool.__aenter__()
        self._pool = pool
      return self._pool

  async def close(self) -> None:
    async with self._lock:
      if self._pool is not None:
        await self._pool.__aexit__(None, None, None)
        self._pool = None


POOL = RetrievalPool()


async def close_retrieval_pool() -> None:
  await POOL.close()


def _expired() -> ProgramError:
  return ProgramError(
    ProgramDiagnostic(kind="session_expired", message="会话已过期，请重新开始")
  )


async def _load(identity: UUID) -> SessionState:
  async with session_uow() as repo:
    snapshot = await repo.load(identity, SESSION_VERSION)
  if snapshot is None:
    raise _expired()
  return snapshot


def _discard_print(_stream: str, _text: str) -> None:
  pass


async def _feed(
  session: AsyncMontySession,
  code: str,
  bindings: dict[str, Callable],
  *,
  internal: bool = False,
) -> Any:
  snapshot = await session.feed_start(
    code,
    external_lookup=bindings,
    print_callback=_discard_print,
    skip_type_check=internal,
  )
  while not isinstance(snapshot, MontyComplete):
    match snapshot:
      case AsyncNameLookupSnapshot():
        snapshot = await snapshot.resume_auto()
      case AsyncFunctionSnapshot() if (
        not snapshot.is_os_function and snapshot.function_name in bindings
      ):
        result = bindings[snapshot.function_name](*snapshot.args, **snapshot.kwargs)
        if inspect.isawaitable(result):
          result = await result
        snapshot = await snapshot.resume({"return_value": result})
      case _:
        raise ValueError("Only retrieval host functions are available")
  return snapshot.output


def _is_class(value: object, name: str) -> bool:
  return isinstance(value, MontyClassProxy) and value.name == name


def _result(value: Any, identity: UUID) -> RetrievalProgramResult:
  if isinstance(value, list) and all(_is_class(item, "Hit") for item in value):
    if len(value) > MAX_RESULTS:
      raise limit_error("result_count", f"More than {MAX_RESULTS} hits")
    items = [
      RetrievalItem(
        entity=item.attributes["entity"],
        score=item.attributes["score"],
        label=item.attributes["title"],
        reasons=item.attributes["reasons"],
      )
      for item in value
    ]
    output = RetrievalProgramResult(items=items, session=identity)
  else:
    # JSON mode normalizes tuples while rejecting VM objects and non-finite numbers.
    import json

    normalized = json.loads(json.dumps(value, allow_nan=False, ensure_ascii=False))
    if isinstance(normalized, list | dict) and len(normalized) > MAX_RESULTS:
      raise limit_error("result_count", f"More than {MAX_RESULTS} output rows")
    output = RetrievalProgramResult(
      value=JSON_VALUE.validate_python(normalized), session=identity
    )
  if len(output.model_dump_json(by_alias=True).encode()) > MAX_OUTPUT_BYTES:
    raise limit_error("output_size", "Program output exceeds 256 KiB")
  return output


def _finalize_expression(script: str) -> tuple[str, tuple[int, int] | None]:
  try:
    body = ast.parse(script).body
  except SyntaxError:
    # Monty reports preflight errors using the submitted source.
    return script, None
  if not body or not isinstance(expression := body[-1], ast.Expr):
    return script, None
  assert expression.end_lineno is not None and expression.end_col_offset is not None
  lines = script.encode().splitlines(keepends=True)
  end = lines[expression.end_lineno - 1]
  lines[expression.end_lineno - 1] = (
    end[: expression.end_col_offset] + b")" + end[expression.end_col_offset :]
  )
  start = lines[expression.lineno - 1]
  lines[expression.lineno - 1] = (
    start[: expression.col_offset]
    + f"{FINALIZER}(".encode()
    + start[expression.col_offset :]
  )
  return b"".join(lines).decode(), (expression.lineno, expression.col_offset + 1)


def _original_column(line: int, column: int, wrapper: tuple[int, int] | None) -> int:
  if wrapper is not None and line == wrapper[0] and column >= wrapper[1]:
    return max(wrapper[1], column - len(FINALIZER) - 1)
  return column


async def _run(
  request: RetrievalProgramRequest, pool: RetrievalPool, script: str
) -> RetrievalProgramResult:
  state = await _load(request.session) if request.session is not None else None
  host = RetrievalHost(state.projection_data if state else b"{}")
  bindings = host.bindings()
  try:
    async with (await pool.get()).checkout(
      script_name=SCRIPT_NAME,
      limits=LIMITS,
      type_check=True,
      type_check_stubs=STUB,
      type_check_format="concise",
    ) as session:
      if state is None:
        await _feed(session, PRELUDE, bindings, internal=True)
      else:
        snapshot = state.snapshot
        try:
          if snapshot.startswith(COMPRESSED_SNAPSHOT):
            decompressor = zlib.decompressobj()
            snapshot = decompressor.decompress(
              snapshot[len(COMPRESSED_SNAPSHOT) :], MAX_SNAPSHOT_BYTES + 1
            )
            if len(snapshot) > MAX_SNAPSHOT_BYTES or not decompressor.eof:
              raise _expired()
          await session.load_session(snapshot)
        except MontyCrashedError:
          raise
        except (MontyError, zlib.error) as error:
          raise _expired() from error
      # Evaluate temporary Query objects before the Monty feed releases them.
      result = await _feed(session, script, bindings)
      output = _result(result, request.session or uuid4())
      blob = await session.dump()
      if len(blob) > MAX_SNAPSHOT_BYTES:
        raise limit_error("snapshot_size", "Session snapshot exceeds 2 MiB")
  finally:
    await host.close()
  async with session_uow() as repo:
    saved = await repo.save(
      output.session,
      COMPRESSED_SNAPSHOT + zlib.compress(blob, 1),
      host.changed_projections(blob),
      SESSION_VERSION,
      state.turn if state else None,
    )
  if not saved:
    async with session_uow() as repo:
      if not await repo.is_active(output.session, SESSION_VERSION):
        raise _expired()
    raise ProgramError(
      ProgramDiagnostic(kind="session_conflict", message="会话已被另一轮更新，请重试")
    )
  return output


def _typing_diagnostic(
  error: MontyTypingError, wrapper: tuple[int, int] | None
) -> ProgramDiagnostic:
  text = error.display().strip()
  location = re.search(r"(?m)^.*?:(\d+):(\d+):", text)
  if not location:
    return ProgramDiagnostic(kind="preflight", message=text[:4096])
  line = int(location[1])
  column = _original_column(line, int(location[2]), wrapper)
  text = text[: location.start(2)] + str(column) + text[location.end(2) :]
  return ProgramDiagnostic(kind="preflight", message=text[:4096], line=line, column=column)


async def run_retrieval_program(
  request: RetrievalProgramRequest,
  *,
  pool: RetrievalPool = POOL,
) -> RetrievalProgramResult:
  wrapper = None
  try:
    async with asyncio.timeout(REQUEST_SECONDS):
      if len(request.script.encode()) > 32768:
        raise limit_error("script_size", "Script exceeds 32 KiB")
      script, wrapper = _finalize_expression(request.script)
      return await _run(request, pool, script)
  except ProgramError:
    raise
  except TimeoutError as error:
    raise limit_error("request_time", "Program request timed out") from error
  except MontyTypingError as error:
    raise ProgramError(_typing_diagnostic(error, wrapper)) from error
  except MontySyntaxError as error:
    frame = next(iter(error.traceback()), None)
    raise ProgramError(
      ProgramDiagnostic(
        kind="preflight",
        message=error.display(format="msg")[:4096],
        line=frame.line if frame else None,
        column=_original_column(frame.line, frame.column, wrapper) if frame else None,
      )
    ) from error
  except MontyRuntimeError as error:
    message = error.display(format="msg")[:4096]
    if isinstance(error.exception(), MemoryError):
      raise limit_error("memory", message) from error
    if isinstance(error.exception(), TimeoutError):
      kind = "turn_time" if "turn" in message.lower() else "feed_time"
      raise limit_error(kind, message) from error
    frame = next(
      (frame for frame in reversed(error.traceback()) if frame.filename == SCRIPT_NAME),
      None,
    )
    raise ProgramError(
      ProgramDiagnostic(
        kind="runtime",
        message=message,
        line=frame.line if frame else None,
        column=_original_column(frame.line, frame.column, wrapper) if frame else None,
      )
    ) from error
  except MontyCrashedError as error:
    if error.timed_out:
      raise limit_error("worker_timeout", "Monty worker did not respond in time") from error
    logger.exception("Retrieval worker exited")
    raise ProgramError(
      ProgramDiagnostic(kind="runtime", message="Retrieval worker exited")
    ) from error
  except (ValueError, TypeError, ValidationError) as error:
    raise ProgramError(
      ProgramDiagnostic(kind="runtime", message=str(error)[:4096])
    ) from error
  except Exception as error:
    logger.exception("Retrieval script failed")
    raise ProgramError(
      ProgramDiagnostic(kind="runtime", message="Retrieval script failed")
    ) from error
