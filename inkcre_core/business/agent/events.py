from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import datetime
import typing

import pydantic

from inkcre_core.schemas.ai import Message, ToolCall, ToolResult

from .persistence import ThreadID


def _utc_now() -> datetime.datetime:
  return datetime.datetime.now(datetime.timezone.utc)


class AgentStartEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["agent_start"] = "agent_start"
  thread_id: ThreadID
  turn_index: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class AgentEndEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["agent_end"] = "agent_end"
  thread_id: ThreadID
  turn_index: int
  termination: str
  model_calls: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class TurnStartEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["turn_start"] = "turn_start"
  thread_id: ThreadID
  turn_index: int
  step: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


@dataclass(frozen=True, slots=True)
class ToolExecution:
  """One effective call and its model-facing result, in declaration order."""

  call: ToolCall
  result: ToolResult
  # Only a successful handler can attest to execution. Hooks may rewrite the result.
  successful_input: pydantic.BaseModel | None = None


class TurnEndEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["turn_end"] = "turn_end"
  thread_id: ThreadID
  turn_index: int
  step: int
  tool_call_count: int
  # Available to live subscribers only, after the whole batch has been appended.
  tool_executions: tuple[ToolExecution, ...] = pydantic.Field(
    default=(), exclude=True, repr=False
  )
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class MessageStartEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["message_start"] = "message_start"
  thread_id: ThreadID
  role: str
  step: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class MessageEndEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["message_end"] = "message_end"
  thread_id: ThreadID
  message: Message
  step: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class ToolExecutionStartEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["tool_execution_start"] = "tool_execution_start"
  thread_id: ThreadID
  tool_call: ToolCall
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class ToolExecutionEndEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["tool_execution_end"] = "tool_execution_end"
  thread_id: ThreadID
  tool_call: ToolCall
  result: ToolResult
  truncated: bool
  elapsed_seconds: float
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class CompactionStartEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["compaction_start"] = "compaction_start"
  thread_id: ThreadID
  reason: typing.Literal["auto", "manual"]
  tokens_before: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class CompactionEndEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["compaction_end"] = "compaction_end"
  thread_id: ThreadID
  reason: typing.Literal["auto", "manual"]
  compacted: bool
  tokens_before: int
  tokens_after: int
  entry_id: str | None = None
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class SteeringAppliedEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["steering_applied"] = "steering_applied"
  thread_id: ThreadID
  message_count: int
  skipped_tool_calls: int = 0
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class FollowUpAppliedEvent(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["followup_applied"] = "followup_applied"
  thread_id: ThreadID
  message_count: int
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


AgentEvent: typing.TypeAlias = typing.Annotated[
  AgentStartEvent
  | AgentEndEvent
  | TurnStartEvent
  | TurnEndEvent
  | MessageStartEvent
  | MessageEndEvent
  | ToolExecutionStartEvent
  | ToolExecutionEndEvent
  | CompactionStartEvent
  | CompactionEndEvent
  | SteeringAppliedEvent
  | FollowUpAppliedEvent,
  pydantic.Field(discriminator="type"),
]

AgentEventListener: typing.TypeAlias = Callable[[AgentEvent], object | Awaitable[object]]
