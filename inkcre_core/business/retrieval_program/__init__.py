"""Run one Python retrieval turn in a process-local Monty pool."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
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

from inkcre_core.persistence.retrieval_program.repository import session_uow
from inkcre_core.persistence.uow import statement_scope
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
STUB = script_api()
REQUEST_SECONDS = 15.0
SESSION_TTL = timedelta(hours=1)
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
COMPRESSED_SNAPSHOT = b"InKCre-zlib\0"
MAX_OUTPUT_BYTES = 256 * 1024
LIMITS: ResourceLimits = {
  "max_memory": 8 * 1024 * 1024,
  "max_feed_duration_secs": 2.0,
  "max_turn_duration_secs": 0.5,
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


async def _load(identity: UUID) -> tuple[bytes, bytes]:
  async with session_uow() as repo:
    snapshot = await repo.load(identity, MONTY_VERSION)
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
  inputs: dict[str, Any] | None = None,
) -> Any:
  snapshot = await session.feed_start(
    code,
    inputs=inputs,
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


async def _run(
  request: RetrievalProgramRequest, pool: RetrievalPool
) -> RetrievalProgramResult:
  if len(request.script.encode()) > 32768:
    raise limit_error("script_size", "Script exceeds 32 KiB")
  snapshot, projections = (
    await _load(request.session) if request.session is not None else (None, b"{}")
  )
  host = RetrievalHost(projections)
  bindings = host.bindings()
  try:
    async with (await pool.get()).checkout(
      script_name=SCRIPT_NAME,
      limits=LIMITS,
      type_check=True,
      type_check_stubs=STUB,
      type_check_format="concise",
    ) as session:
      if snapshot is None:
        await _feed(session, PRELUDE, bindings, internal=True)
      else:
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
      result = await _feed(session, request.script, bindings, inputs={"_live_queries": []})
      if _is_class(result, "Query"):
        result = await _feed(
          session,
          "_output = fetch(_result)\n_result = None\n_output",
          bindings,
          inputs={"_result": result},
          internal=True,
        )
      output = _result(result, uuid4())
      await _feed(session, "_live_queries = None\n_output = None", bindings, internal=True)
      blob = await session.dump()
      if len(blob) > MAX_SNAPSHOT_BYTES:
        raise limit_error("snapshot_size", "Session snapshot exceeds 2 MiB")
  finally:
    await host.close()
  async with session_uow() as repo:
    await repo.save(
      output.session,
      COMPRESSED_SNAPSHOT + zlib.compress(blob, 1),
      host.dump_projections(),
      MONTY_VERSION,
      SESSION_TTL,
    )
  return output


def _typing_diagnostic(error: MontyTypingError) -> ProgramDiagnostic:
  text = error.display().strip()
  location = re.search(r"(?m)^.*?:(\d+):(\d+):", text)
  return ProgramDiagnostic(
    kind="preflight",
    message=text[:4096],
    line=int(location[1]) if location else None,
    column=int(location[2]) if location else None,
  )


async def run_retrieval_program(
  request: RetrievalProgramRequest,
  *,
  pool: RetrievalPool = POOL,
) -> RetrievalProgramResult:
  try:
    async with asyncio.timeout(REQUEST_SECONDS), statement_scope():
      return await _run(request, pool)
  except ProgramError:
    raise
  except TimeoutError as error:
    raise limit_error("request_time", "Program request timed out") from error
  except MontyTypingError as error:
    raise ProgramError(_typing_diagnostic(error)) from error
  except MontySyntaxError as error:
    frame = next(iter(error.traceback()), None)
    raise ProgramError(
      ProgramDiagnostic(
        kind="preflight",
        message=error.display(format="msg")[:4096],
        line=frame.line if frame else None,
        column=frame.column if frame else None,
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
        column=frame.column if frame else None,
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
