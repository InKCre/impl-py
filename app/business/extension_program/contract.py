"""Typed Python functions that an active Extension can offer to a host."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork


class FunctionError(ValueError):
  """Business rejection safe to return to the program author."""


@dataclass
class ProgramContext:
  graph: GraphUnitOfWork
  download_origin: str | None
  publish_download: Callable[[bytes, str, str], str]
  state: dict[str, Any] = field(default_factory=dict)

  def require_download_origin(self) -> None:
    if self.download_origin is None:
      raise FunctionError("Set MCP_PUBLIC_BASE_URL to the public address of this Peer")


@dataclass(frozen=True)
class Function[Input: BaseModel]:
  name: str
  description: str
  input: type[Input]
  output: TypeAdapter
  handler: Callable[[ProgramContext, Input], Awaitable[Any]]
  writes: bool = False

  async def call(self, context: ProgramContext, args: object) -> Any:
    try:
      value = self.input.model_validate(args)
    except ValidationError as error:
      issues = [
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
        for item in error.errors(
          include_input=False, include_context=False, include_url=False
        )
      ]
      raise FunctionError("; ".join(issues)) from error
    result = self.output.validate_python(await self.handler(context, value), strict=True)
    return self.output.dump_python(result, mode="json", warnings="error")


@dataclass(frozen=True)
class ExtensionProgram:
  description: str
  guide: str
  functions: tuple[Function, ...]
  write_guide: str = ""
