"""Run one Python retrieval turn in a process-local Monty pool."""

import ast
import asyncio
from importlib.resources import files
import logging
import re
from typing import Any
from uuid import UUID, uuid4
import zlib

from pydantic import JsonValue, TypeAdapter, ValidationError
from pydantic_monty import (
  MontyClassProxy,
  MontyCrashedError,
  MontyError,
  MontyRuntimeError,
  MontySyntaxError,
  MontyTypingError,
  __version__ as MONTY_VERSION,
)

from inkcre_core.business.python_program import (
  LIMITS,
  MAX_OUTPUT_BYTES,
  POOL,
  REQUEST_SECONDS,
  ProgramPool as RetrievalPool,
  feed,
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
CALL_PREFIX = f"{FINALIZER}(("
_LOCATION = re.compile(rf"(?m)^{re.escape(SCRIPT_NAME)}:(\d+):(\d+):")
STUB = script_api() + f"\ndef {FINALIZER}(result: object) -> object: ...\n"
SESSION_VERSION = f"{MONTY_VERSION}:4"
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
COMPRESSED_SNAPSHOT = b"InKCre-zlib\0"
JSON_VALUE = TypeAdapter(JsonValue)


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


def _is_class(value: object, name: str) -> bool:
  return isinstance(value, MontyClassProxy) and value.name == name


def _result(
  value: Any, identity: UUID, diagnostics: list[ProgramDiagnostic]
) -> RetrievalProgramResult:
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
  output.diagnostics = diagnostics
  if len(output.model_dump_json(by_alias=True).encode()) > MAX_OUTPUT_BYTES:
    raise limit_error("output_size", "Program output exceeds 256 KiB")
  return output


def _finalize_expression(script: str) -> tuple[str, str | None]:
  try:
    body = ast.parse(script).body
  except SyntaxError:
    # Monty reports preflight errors using the submitted source.
    return script, None
  if not body or not isinstance(expression := body[-1], ast.Expr):
    return script, None
  assert expression.end_lineno is not None and expression.end_col_offset is not None
  # AST offsets are UTF-8 bytes. Monty reports columns in characters.
  lines = script.encode().splitlines(keepends=True)
  start, end = expression.lineno - 1, expression.end_lineno - 1
  left, right = expression.col_offset, expression.end_col_offset
  before = lines[start][:left]
  # Group even an unparenthesized tuple as one argument.
  lines[end] = lines[end][:right] + b"))" + lines[end][right:]
  lines[start] = before + CALL_PREFIX.encode() + lines[start][left:]
  prefix = b"".join(lines[:start]) + before
  return b"".join(lines).decode(), prefix.decode()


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
        await feed(session, PRELUDE, bindings, internal=True)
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
      result = await feed(session, script, bindings)
      output = _result(result, request.session or uuid4(), host.diagnostics)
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


def _diagnostic(
  error: MontyTypingError | MontySyntaxError | MontyRuntimeError, prefix: str | None
) -> ProgramDiagnostic:
  # The type checker uses Python newlines, runtime frames count LF only.
  if prefix is not None and isinstance(error, MontyTypingError):
    prefix = prefix.replace("\r\n", "\n").replace("\r", "\n")
  start_line = prefix.count("\n") + 1 if prefix is not None else 0
  start_column = len((prefix or "").rpartition("\n")[2]) + 1

  def column(line: int, position: int) -> int:
    if line != start_line or position < start_column:
      return position
    return max(start_column, position - len(CALL_PREFIX))

  if isinstance(error, MontyTypingError):

    def relocate(match: re.Match[str]) -> str:
      row = int(match[1])
      return f"{SCRIPT_NAME}:{row}:{column(row, int(match[2]))}:"

    text = _LOCATION.sub(relocate, error.display().strip())
    first = _LOCATION.search(text)
    return ProgramDiagnostic(
      kind="preflight",
      message=text[:4096],
      line=int(first[1]) if first else None,
      column=int(first[2]) if first else None,
    )

  message = error.display(format="msg")[:4096]
  cause = error.exception()
  if isinstance(cause, MemoryError):
    raise limit_error("memory", message) from error
  if isinstance(cause, TimeoutError):
    kind = "turn_time" if "turn" in message.lower() else "feed_time"
    raise limit_error(kind, message) from error
  # Each input has its own filename. Skip the prelude and older turns.
  frames = error.traceback()
  frame = next((f for f in reversed(frames) if f.filename == frames[0].filename), None)
  return ProgramDiagnostic(
    kind="preflight" if isinstance(error, MontySyntaxError) else "runtime",
    message=message,
    line=frame.line if frame else None,
    column=column(frame.line, frame.column) if frame else None,
  )


async def run_retrieval_program(
  request: RetrievalProgramRequest,
  *,
  pool: RetrievalPool = POOL,
) -> RetrievalProgramResult:
  prefix = None
  try:
    async with asyncio.timeout(REQUEST_SECONDS):
      if len(request.script.encode()) > 32768:
        raise limit_error("script_size", "Script exceeds 32 KiB")
      script, prefix = _finalize_expression(request.script)
      return await _run(request, pool, script)
  except ProgramError:
    raise
  except TimeoutError as error:
    raise limit_error("request_time", "Program request timed out") from error
  except (MontyTypingError, MontySyntaxError, MontyRuntimeError) as error:
    raise ProgramError(_diagnostic(error, prefix)) from error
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
