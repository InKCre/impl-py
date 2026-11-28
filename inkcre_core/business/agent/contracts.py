"""Agent Tool binding and runtime failure contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import inspect
import typing

import pydantic

from inkcre_core.schemas.ai import FunctionTool, JSONValue


AgentToolHandler: typing.TypeAlias = Callable[
  [pydantic.BaseModel],
  JSONValue | Awaitable[JSONValue],
]
AgentToolInputModelFactory: typing.TypeAlias = Callable[[], type[pydantic.BaseModel]]


class AgentError(RuntimeError):
  """Base failure exposed by the Agent domain."""


class AgentNotFoundError(AgentError):
  pass


class AgentToolBindingError(AgentError):
  pass


class DuplicateAgentToolRegistrationError(AgentToolBindingError):
  pass


class MissingAgentToolError(AgentToolBindingError):
  pass


class AgentTurnActiveError(AgentError):
  pass


class ToolExecutionError(Exception):
  """A Tool-owned actionable failure intended for the model."""

  def __init__(self, content: JSONValue):
    super().__init__("Agent Tool execution failed")
    self.content = content


@dataclass(frozen=True)
class BoundAgentTool:
  """One run-local Tool schema, validation model and code-owned handler."""

  definition: FunctionTool
  input_model: type[pydantic.BaseModel]
  handler: AgentToolHandler


@dataclass(frozen=True)
class AgentToolRegistration:
  """An exact Tool definition owned by the module that implements it."""

  tool_id: str
  handler: AgentToolHandler
  description: str
  input_model: type[pydantic.BaseModel]
  input_model_factory: AgentToolInputModelFactory | None

  @classmethod
  def from_handler(
    cls,
    handler: typing.Callable[..., object],
    tool_id: str,
    *,
    description: str,
    input_model_factory: AgentToolInputModelFactory | None = None,
  ) -> AgentToolRegistration:
    if not tool_id:
      raise AgentToolBindingError("Agent Tool ID must not be empty")
    signature = inspect.signature(handler)
    parameters = tuple(signature.parameters.values())
    if len(parameters) != 1:
      raise AgentToolBindingError(
        f"Agent Tool {tool_id!r} handler must accept exactly one input model"
      )
    hints = typing.get_type_hints(handler)
    annotation = hints.get(parameters[0].name)
    if not isinstance(annotation, type) or not issubclass(annotation, pydantic.BaseModel):
      raise AgentToolBindingError(
        f"Agent Tool {tool_id!r} input must be annotated with a Pydantic model"
      )
    return cls(
      tool_id=tool_id,
      handler=typing.cast(AgentToolHandler, handler),
      description=description,
      input_model=annotation,
      input_model_factory=input_model_factory,
    )

  def bind(self) -> BoundAgentTool:
    input_model = (
      self.input_model_factory()
      if self.input_model_factory is not None
      else self.input_model
    )
    if not isinstance(input_model, type) or not issubclass(input_model, pydantic.BaseModel):
      raise AgentToolBindingError(
        f"Agent Tool {self.tool_id!r} did not produce a Pydantic input model"
      )
    return BoundAgentTool(
      definition=FunctionTool(
        id=self.tool_id,
        description=self.description,
        input_schema=input_model.model_json_schema(),
      ),
      input_model=input_model,
      handler=self.handler,
    )
