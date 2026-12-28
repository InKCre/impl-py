from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import pydantic

from inkcre_core.schemas.ai import FunctionTool, JSONValue, ToolCall, ToolResult


type AgentToolHandler[Input: pydantic.BaseModel] = Callable[
  [Input],
  JSONValue | Awaitable[JSONValue],
]
type AgentToolInputModelFactory[Input: pydantic.BaseModel] = Callable[[], type[Input]]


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


def check_cancelled() -> None:
  if (task := asyncio.current_task()) is not None and task.cancelling():
    raise asyncio.CancelledError


class ToolExecutionError(Exception):
  """A Tool-owned actionable failure intended for the model."""

  def __init__(self, content: JSONValue):
    super().__init__("Agent Tool execution failed")
    self.content = content


@dataclass(frozen=True)
class BoundAgentTool[Input: pydantic.BaseModel]:
  """One run-local Tool schema, validation model and code-owned handler."""

  definition: FunctionTool
  input_model: type[Input]
  handler: AgentToolHandler[Input]
  truncate_output: bool = True

  @classmethod
  def from_handler(
    cls,
    name: str,
    inputs: type[Input],
    handler: AgentToolHandler[Input],
    *,
    description: str,
    truncate_output: bool = True,
  ) -> BoundAgentTool[Input]:
    """Derive the advertised schema from the model that will validate calls."""
    definition = FunctionTool(
      id=name, description=description, input_schema=inputs.model_json_schema()
    )
    return cls(definition, inputs, handler, truncate_output)


@dataclass(frozen=True, slots=True)
class ToolExecution:
  """One effective call and its model-facing result, in declaration order."""

  call: ToolCall
  result: ToolResult
  # Only a successful handler can attest to execution. Hooks may rewrite the result.
  successful_input: pydantic.BaseModel | None = None
