"""Admit active extensions and run one atomic, stateless program."""

import asyncio
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import json
import logging
import re
from typing import Any, NoReturn

from pydantic import JsonValue, SecretStr
from pydantic_monty import (
  AsyncFunctionSnapshot,
  MontyCrashedError,
  MontyRuntimeError,
  MontySyntaxError,
)

from sqlalchemy.exc import DBAPIError

from inkcre_core.libs.obsrv.telemetry import operation
from app.business.downloads import DOWNLOADS, DownloadError
from app.business.extension import EXTENSION_HOST
from inkcre_core.business.python_program import (
  LIMITS,
  MAX_OUTPUT_BYTES,
  POOL,
  REQUEST_SECONDS,
  UnavailableFunction,
  feed,
)
from inkcre_core.libs.obsrv.database_traffic import database_function
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.schemas.retrieval_program import ProgramError, limit_error

from .contract import ExtensionProgram, Function, FunctionError, ProgramContext
from .core import CORE_IDENTITY, CORE_PROGRAM
from .stubs import extension_stub

logger = logging.getLogger(__name__)


SCRIPT_NAME = "extension.py"
LOCK_FAILURES = {"55P03", "40P01"}  # lock timeout, deadlock
MAX_OUTPUT_DEPTH = 64  # MCP serialization fails on deeper values, after the commit.


@dataclass(frozen=True)
class ExtensionAccess:
  write: bool
  blocks: frozenset[int] | None = None


@dataclass(frozen=True)
class Grant:
  identity: str
  program: ExtensionProgram
  write: bool


@contextmanager
def _grants(
  configured: Mapping[str, ExtensionAccess], *, admit: bool = False
) -> Generator[dict[str, Grant], None, None]:
  with ExitStack() as stack:
    grants = {}
    core = configured.get(CORE_IDENTITY)
    if core is not None and core.blocks is None:
      grants["core"] = Grant(CORE_IDENTITY, CORE_PROGRAM, core.write)
    for name, running in tuple(EXTENSION_HOST.running.items()):
      short = name.rsplit("/", 1)[-1]
      if name not in configured or running.phase != "active":
        continue
      if short == "core" and CORE_IDENTITY in configured:
        continue
      extension = running.extension_class
      access = configured[name]
      program = (
        extension.python_program()
        if access.blocks is None
        else extension.python_program_for_blocks(access.blocks)
      )
      if program is None:
        continue
      if not admit or stack.enter_context(EXTENSION_HOST._admit(extension)):
        grants[short] = Grant(name, program, access.write)
    yield grants


def describe_extensions(configured: Mapping[str, ExtensionAccess]) -> str:
  with _grants(configured) as grants:
    entries = []
    for name, grant in sorted(grants.items()):
      description = " ".join(grant.program.description.split())[:100]
      candidate = ", ".join((*entries, f"{name}: {description}"))
      # The two wire schemas together must stay under 4 KiB with any catalog.
      if len(json.dumps(candidate)) > 600:
        entries.append("see help() for more")
        break
      entries.append(f"{name}: {description}")
  return ", ".join(entries) or "none"


class ExtensionProgramError(ValueError):
  def __init__(
    self, kind: str, message: str, line: int | None = None, *, reason: str | None = None
  ) -> None:
    super().__init__(message[:4096])
    self.kind = kind
    self.reason = reason
    self.line = line

  def diagnostic(self) -> dict[str, object]:
    result: dict[str, object] = {"kind": self.kind, "message": str(self)}
    if self.line is not None:
      result["line"] = self.line
    return result


class Bindings:
  def __init__(self, grants: dict[str, Grant], context: ProgramContext, *, writable: bool):
    self.grants = grants
    self.context = context
    self.writable = writable

  def help(self, extension: str | None = None, function: str | None = None) -> str:
    if extension is None:
      return (
        "\n".join(
          f"{name}: {grant.program.description}"
          for name, grant in sorted(self.grants.items())
        )
        or "No active extensions are exposed by this Sink."
      )
    if not isinstance(extension, str):
      raise FunctionError("Pass the extension name as a string")
    grant = self.grants.get(extension)
    if grant is None:
      raise FunctionError(
        f"Extension {extension!r} is disabled or unavailable to this Sink"
      )
    prefix = extension.replace("-", "_")
    if function is not None and function != "*":
      if not isinstance(function, str):
        raise FunctionError("Pass the function name as a string")
      short = function.removeprefix(prefix + "_")
      for candidate in grant.program.functions:
        if candidate.name == short and (not candidate.writes or grant.write):
          selected = replace(grant.program, functions=(candidate,))
          return extension_stub(extension, selected, writable=grant.write)
      raise FunctionError("No such function available to this Sink")
    sections = [grant.program.guide]
    if grant.write and grant.program.write_guide:
      sections.append(grant.program.write_guide)
    sections.append(
      extension_stub(
        extension,
        grant.program,
        writable=grant.write,
        overview=function is None,
      )
    )
    return "\n\n".join(sections)

  def bind(self, name: str, function: Function, context: ProgramContext) -> Callable:
    async def call(*positional: object, **named: object) -> Any:
      if len(positional) > 1 or (positional and named) or named.keys() - {"args"}:
        raise FunctionError("Pass at most one arguments object")
      args = positional[0] if positional else named.get("args", {})
      with database_function(name):
        return await function.call(context, args)

    return call

  def functions(self, password: SecretStr | None) -> dict[str, Callable]:
    functions: dict[str, Callable] = {"help": self.help}
    for name, grant in self.grants.items():
      context = (
        replace(self.context, password=password)
        if grant.identity == CORE_IDENTITY
        else self.context
      )
      for function in grant.program.functions:
        if not function.writes or (self.writable and grant.write):
          key = f"{name.replace('-', '_')}_{function.name}"
          functions[key] = self.bind(key, function, context)
    return functions


def _raise_if_locked(error: Exception, line: int | None = None) -> None:
  if (
    isinstance(error, DBAPIError) and getattr(error.orig, "sqlstate", None) in LOCK_FAILURES
  ):
    raise ExtensionProgramError(
      "busy", "Another action is in progress and nothing was saved; run it again", line
    ) from error


def _call_error(
  source: bytes, error: Exception, snapshot: AsyncFunctionSnapshot
) -> NoReturn:
  line = source.count(b"\n", 0, snapshot.position.start) + 1
  if isinstance(error, (FunctionError, UnavailableFunction)):
    reason = error.reason if isinstance(error, FunctionError) else "unavailable_function"
    raise ExtensionProgramError(
      "function_error", str(error), line, reason=reason
    ) from error
  logger.error("Extension function failed (%s)", type(error).__name__)
  _raise_if_locked(error, line)
  raise ExtensionProgramError(
    "function_error", "Extension function failed", line, reason="unexpected"
  ) from error


def _deeper_than(value: JsonValue, limit: int) -> bool:
  if not isinstance(value, (dict, list)):
    return False
  children = value.values() if isinstance(value, dict) else value
  return limit == 0 or any(_deeper_than(child, limit - 1) for child in children)


async def run_extension_program(
  script: str,
  configured: Callable[[], Mapping[str, ExtensionAccess]],
  *,
  writable: bool,
  password: SecretStr | None = None,
) -> JsonValue:
  source = script.encode()
  if len(source) > 32768:
    raise limit_error("script_size", "Script exceeds 32 KiB")
  published: list[str] = []

  async def publish(body: bytes, media_type: str, filename: str) -> str:
    try:
      token, url = await DOWNLOADS.publish(body, media_type, filename)
    except DownloadError as error:
      raise FunctionError(str(error)) from error
    published.append(token)
    return url

  completed = saving = False
  try:
    try:
      async with asyncio.timeout(REQUEST_SECONDS):
        async with (await POOL.get()).checkout(
          script_name=SCRIPT_NAME, limits=LIMITS
        ) as session:
          requested = configured()
          with (
            _grants(requested, admit=True) as grants,
            operation(
              "extension.program",
              attributes={"inkcre.extension.budget_ms": int(REQUEST_SECONDS * 1000)},
            ),
          ):
            if not requested or (
              writable and not any(grant.write for grant in grants.values())
            ):
              raise ExtensionProgramError(
                "permission_denied", "No active extensions are granted this access"
              )
            async with program_transaction(writable=writable) as graph:
              bindings = Bindings(
                grants,
                ProgramContext(graph, publish),
                writable=writable,
              )
              result = await feed(
                session,
                script,
                bindings.functions(password if writable else None),
                on_call_error=lambda error, snapshot: _call_error(source, error, snapshot),
              )
              payload = json.dumps(result, allow_nan=False, ensure_ascii=False)
              if len(payload.encode()) > MAX_OUTPUT_BYTES:
                raise limit_error("output_size", "Program output exceeds 256 KiB")
              value = json.loads(payload)
              if _deeper_than(value, MAX_OUTPUT_DEPTH):
                raise limit_error("output_depth", "Program output is nested too deeply")
              saving = writable
            completed = True
            return value
    except Exception as error:
      if not saving:
        raise
      logger.error("Extension action outcome is unknown (%s)", type(error).__name__)
      raise ExtensionProgramError(
        "outcome_unknown",
        "The action may have been saved; check before running it again",
      ) from error
  except TimeoutError as error:
    raise limit_error("request_time", "Program request timed out") from error
  except MontyCrashedError as error:
    if error.timed_out:
      raise limit_error("worker_timeout", "Monty worker did not respond in time") from error
    raise ExtensionProgramError("runtime", "Monty worker exited") from error
  except (MontyRuntimeError, MontySyntaxError) as error:
    frame = next(iter(reversed(error.traceback())), None)
    message = error.display(format="msg")
    if isinstance(error, MontyRuntimeError):
      # Missing or ungranted functions have no host binding.
      message = re.sub(r"^NameError:", "Unavailable name:", message)
    raise ExtensionProgramError(
      "preflight" if isinstance(error, MontySyntaxError) else "runtime",
      message,
      frame.line if frame else None,
    ) from error
  except (ProgramError, ExtensionProgramError):
    raise
  except (TypeError, ValueError) as error:
    raise ExtensionProgramError("runtime", "Program must return a JSON value") from error
  except Exception as error:
    logger.error("Extension program failed (%s)", type(error).__name__)
    _raise_if_locked(error)
    raise ExtensionProgramError("runtime", "Extension program failed") from error
  finally:
    if not completed:
      for token in published:
        DOWNLOADS.discard(token)
