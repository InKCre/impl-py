from __future__ import annotations

from collections.abc import Callable
import datetime
import typing

import pydantic

from inkcre_core.schemas.ai import Message, ToolCall, ToolResult

from .persistence import ThreadID


def _utc_now() -> datetime.datetime:
  return datetime.datetime.now(datetime.timezone.utc)


class _Event(pydantic.BaseModel, extra="forbid", frozen=True):
  thread_id: ThreadID
  timestamp: datetime.datetime = pydantic.Field(default_factory=_utc_now)


class AgentStartEvent(_Event):
  type: typing.Literal["agent_start"] = "agent_start"
  turn_index: int


class AgentEndEvent(_Event):
  type: typing.Literal["agent_end"] = "agent_end"
  turn_index: int
  termination: str
  model_calls: int


class TurnStartEvent(_Event):
  type: typing.Literal["turn_start"] = "turn_start"
  turn_index: int
  step: int


class TurnEndEvent(_Event):
  type: typing.Literal["turn_end"] = "turn_end"
  turn_index: int
  step: int
  tool_call_count: int


class MessageStartEvent(_Event):
  type: typing.Literal["message_start"] = "message_start"
  role: str
  step: int


class MessageEndEvent(_Event):
  type: typing.Literal["message_end"] = "message_end"
  message: Message
  step: int


class ToolExecutionStartEvent(_Event):
  type: typing.Literal["tool_execution_start"] = "tool_execution_start"
  tool_call: ToolCall


class ToolExecutionEndEvent(_Event):
  type: typing.Literal["tool_execution_end"] = "tool_execution_end"
  tool_call: ToolCall
  result: ToolResult
  truncated: bool
  elapsed_seconds: float


class CompactionStartEvent(_Event):
  type: typing.Literal["compaction_start"] = "compaction_start"
  reason: typing.Literal["auto", "manual"]
  tokens_before: int


class CompactionEndEvent(_Event):
  type: typing.Literal["compaction_end"] = "compaction_end"
  reason: typing.Literal["auto", "manual"]
  compacted: bool
  tokens_before: int
  tokens_after: int
  entry_id: str | None = None


class SteeringAppliedEvent(_Event):
  type: typing.Literal["steering_applied"] = "steering_applied"
  message_count: int
  skipped_tool_calls: int = 0


class FollowUpAppliedEvent(_Event):
  type: typing.Literal["followup_applied"] = "followup_applied"
  message_count: int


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

AgentEventListener: typing.TypeAlias = Callable[[AgentEvent], None]
