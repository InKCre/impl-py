"""Admit active extensions and run one atomic, stateless program."""

import asyncio
from collections.abc import Callable, Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import re
from typing import Any, NoReturn

from pydantic import BaseModel, JsonValue
from pydantic_monty import (
  AsyncFunctionSnapshot,
  MontyCrashedError,
  MontyRuntimeError,
  MontySyntaxError,
)

from sqlalchemy.exc import DBAPIError

from app.business.extension import EXTENSION_HOST
from app.http import get_public_http_base_url
from inkcre_core.business.python_program import (
  LIMITS,
  MAX_OUTPUT_BYTES,
  POOL,
  REQUEST_SECONDS,
  UnavailableFunction,
  feed,
)
from inkcre_core.persistence.extension_program.uow import program_transaction
from inkcre_core.schemas.deployment_config import INTERNAL_CONFIG_PREFIX
from inkcre_core.schemas.retrieval_program import ProgramError, limit_error

from .contract import ExtensionProgram, Function, FunctionError, ProgramContext
from .downloads import Downloads
from .stubs import extension_stub

logger = logging.getLogger(__name__)
SCRIPT_NAME = "extension.py"
LOCK_FAILURES = {"55P03", "40P01"}  # lock timeout, deadlock


@dataclass(frozen=True)
class Grant:
  identity: str
  program: ExtensionProgram
  write: bool


@contextmanager
def _grants(
  configured: Mapping[str, bool], *, admit: bool = False
) -> Generator[dict[str, Grant], None, None]:
  with ExitStack() as stack:
    grants = {}
    for name, running in tuple(EXTENSION_HOST.running.items()):
      short = name.rsplit("/", 1)[-1]
      if name not in configured or running.phase != "active":
        continue
      extension = running.extension_class
      program = extension.python_program()
      if program is None:
        continue
      if not admit or stack.enter_context(EXTENSION_HOST._admit(extension)):
        grants[short] = Grant(name, program, configured[name])
    yield grants


def describe_extensions(configured: Mapping[str, bool]) -> str:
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


class Receipt(BaseModel):
  script_hash: str
  used: dict[str, bool]
  value: JsonValue


class ExtensionProgramError(ValueError):
  def __init__(self, kind: str, message: str, line: int | None = None) -> None:
    super().__init__(message[:4096])
    self.kind = kind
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
    self.used: dict[str, bool] = {}

  def help(self, extension: str | None = None) -> str:
    if extension is None:
      for grant in self.grants.values():
        self.used.setdefault(grant.identity, False)
      return (
        "\n".join(
          f"{name}: {grant.program.description}"
          for name, grant in sorted(self.grants.items())
        )
        or "No active extensions are exposed by this Sink."
      )
    grant = self.grants.get(extension)
    if grant is None:
      raise FunctionError(
        f"Extension {extension!r} is disabled or unavailable to this Sink"
      )
    self.used.setdefault(grant.identity, False)
    sections = [grant.program.guide]
    if grant.write and grant.program.write_guide:
      sections.append(grant.program.write_guide)
    sections.append(
      extension_stub(extension.replace("-", "_"), grant.program, writable=grant.write)
    )
    return "\n\n".join(sections)

  def bind(self, name: str, function: Function) -> Callable:
    async def call(args: object) -> Any:
      self.used[name] = self.used.get(name, False) or function.writes
      return await function.call(self.context, args)

    return call

  def functions(self) -> dict[str, Callable]:
    functions: dict[str, Callable] = {"help": self.help}
    for name, grant in self.grants.items():
      for function in grant.program.functions:
        if not function.writes or (self.writable and grant.write):
          functions[f"{name.replace('-', '_')}_{function.name}"] = self.bind(
            grant.identity, function
          )
    return functions


def _raise_if_locked(error: Exception, line: int | None = None) -> None:
  if (
    isinstance(error, DBAPIError) and getattr(error.orig, "sqlstate", None) in LOCK_FAILURES
  ):
    raise ExtensionProgramError(
      "busy", "Another action is in progress; retry using the same idempotency key", line
    ) from error


def _call_error(
  source: bytes, error: Exception, snapshot: AsyncFunctionSnapshot
) -> NoReturn:
  line = source.count(b"\n", 0, snapshot.position.start) + 1
  if isinstance(error, (FunctionError, UnavailableFunction, TypeError)):
    raise ExtensionProgramError("function_error", str(error), line) from error
  logger.error("Extension function failed (%s)", type(error).__name__)
  _raise_if_locked(error, line)
  raise ExtensionProgramError(
    "function_error", "Extension function failed", line
  ) from error


async def run_extension_program(
  script: str,
  configured: Callable[[], Mapping[str, bool]],
  sink_id: int,
  downloads: Downloads,
  *,
  idempotency_key: str | None = None,
) -> JsonValue:
  source = script.encode()
  if len(source) > 32768:
    raise limit_error("script_size", "Script exceeds 32 KiB")
  writable = idempotency_key is not None
  published: list[str] = []

  async def publish(body: bytes, media_type: str, filename: str) -> str:
    if writable:
      # A replayed receipt would outlive the file it links to.
      raise FunctionError("Export files with query_extensions, after the action succeeds")
    base_url = await get_public_http_base_url()
    if base_url is None:
      raise FunctionError("Set Public HTTP URL in this Peer's config to export files")
    key, url = downloads.publish(base_url, body, media_type, filename)
    published.append(key)
    return url

  completed = False
  try:
    async with asyncio.timeout(REQUEST_SECONDS):
      async with (await POOL.get()).checkout(
        script_name=SCRIPT_NAME, limits=LIMITS
      ) as session:
        requested = configured()
        with _grants(requested, admit=True) as grants:
          if not requested or (
            writable and not any(grant.write for grant in grants.values())
          ):
            raise ExtensionProgramError(
              "permission_denied", "No active extensions are granted this access"
            )
          async with program_transaction(writable=writable) as transaction:
            receipt_id = ""
            script_hash = ""
            if idempotency_key is not None:
              receipt_id = f"{sink_id}:{sha256(idempotency_key.encode()).hexdigest()}"
              script_hash = sha256(source).hexdigest()
              await transaction.graph.blocks.acquire_transaction_lock(
                INTERNAL_CONFIG_PREFIX + receipt_id
              )
              previous = await transaction.receipts.get_receipt(receipt_id)
              if previous is not None:
                receipt = Receipt.model_validate(previous)
                if receipt.script_hash != script_hash:
                  raise ExtensionProgramError(
                    "idempotency_conflict", "Key already used with a different script"
                  )
                allowed = {grant.identity: grant.write for grant in grants.values()}
                if any(
                  name not in allowed or (write and not allowed[name])
                  for name, write in receipt.used.items()
                ):
                  raise ExtensionProgramError(
                    "permission_denied", "Extensions used by this action are unavailable"
                  )
                return receipt.value
            bindings = Bindings(
              grants, ProgramContext(transaction.graph, publish), writable=writable
            )
            result = await feed(
              session,
              script,
              bindings.functions(),
              on_call_error=lambda error, snapshot: _call_error(source, error, snapshot),
            )
            payload = json.dumps(result, allow_nan=False, ensure_ascii=False)
            if len(payload.encode()) > MAX_OUTPUT_BYTES:
              raise limit_error("output_size", "Program output exceeds 256 KiB")
            value = json.loads(payload)
            if receipt_id:
              receipt = Receipt(script_hash=script_hash, used=bindings.used, value=value)
              await transaction.receipts.save_receipt(receipt_id, receipt.model_dump())
          completed = True
          return value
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
    raise ExtensionProgramError(
      "runtime", "Extension program failed; retry using the same idempotency key"
    ) from error
  finally:
    if not completed:
      for key in published:
        downloads.discard(key)
