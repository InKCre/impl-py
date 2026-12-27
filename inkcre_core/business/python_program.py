"""Shared process pool and host dispatch for sandboxed Python programs."""

import asyncio
from collections.abc import Callable
import inspect
import os
from typing import Any, NoReturn

from pydantic_monty import (
  AsyncFunctionSnapshot,
  AsyncMonty,
  AsyncMontySession,
  AsyncNameLookupSnapshot,
  MontyComplete,
  ResourceLimits,
)

from inkcre_core.schemas.retrieval_program import MAX_SCRIPT_BYTES, limit_error

REQUEST_SECONDS = 15.0
MAX_OUTPUT_BYTES = 256 * 1024
LIMITS: ResourceLimits = {
  "max_memory": 8 * 1024 * 1024,
  "max_feed_duration_secs": 2.0,
  "max_turn_duration_secs": 0.5,
  # Collect unreachable cycles before their projection handles enter the dump.
  "gc_interval": 0,
}


def script_bytes(script: str) -> bytes:
  source = script.encode()
  if len(source) > MAX_SCRIPT_BYTES:
    raise limit_error("script_size", "Script exceeds 32 KiB")
  return source


def check_output(payload: str) -> None:
  if len(payload.encode()) > MAX_OUTPUT_BYTES:
    raise limit_error("output_size", "Program output exceeds 256 KiB")


class ProgramPool:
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


POOL = ProgramPool()


class UnavailableFunction(ValueError):
  """A script tried to invoke a function outside its bindings."""

  def __init__(self, name: str) -> None:
    super().__init__(f"Function {name!r} is unavailable to this program")


def _discard_print(_stream: str, _text: str) -> None:
  pass


async def feed(
  session: AsyncMontySession,
  code: str,
  bindings: dict[str, Callable],
  *,
  internal: bool = False,
  on_call_error: Callable[[Exception, AsyncFunctionSnapshot], NoReturn] | None = None,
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
        try:
          result = bindings[snapshot.function_name](*snapshot.args, **snapshot.kwargs)
          if inspect.isawaitable(result):
            result = await result
        except Exception as error:
          if on_call_error is not None:
            on_call_error(error, snapshot)
          raise
        snapshot = await snapshot.resume({"return_value": result})
      case AsyncFunctionSnapshot() if on_call_error is not None:
        on_call_error(UnavailableFunction(snapshot.function_name), snapshot)
      case _:
        raise ValueError("Only retrieval host functions are available")
  return snapshot.output
