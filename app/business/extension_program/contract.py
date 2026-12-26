"""Typed Python functions that an active Extension can offer to a host."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, SecretStr, TypeAdapter, ValidationError

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork


class FunctionError(ValueError):
  """Business rejection safe to return to the program author."""

  def __init__(self, message: str, *, reason: str = "rejected"):
    super().__init__(message)
    self.reason = reason


@dataclass
class ProgramContext:
  graph: GraphUnitOfWork
  publish_download: Callable[[bytes, str, str], Awaitable[str]]
  state: dict[str, Any] = field(default_factory=dict)
  password: SecretStr | None = field(default=None, repr=False)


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
      raise FunctionError("; ".join(issues), reason="invalid_input") from error
    result = self.output.validate_python(await self.handler(context, value), strict=True)
    return self.output.dump_python(result, mode="json", warnings="error")


@dataclass(frozen=True)
class ExtensionProgram:
  description: str
  guide: str
  functions: tuple[Function, ...]
  write_guide: str = ""
