from __future__ import annotations

from dataclasses import dataclass
import typing

import pydantic

from inkcre_core.schemas.ai import JSONValue, Message, ToolCall, ToolResult, UserMessage

from .compaction import CompactionConfig, CompactionPlan
from .events import AgentEvent
from .truncation import ToolOutputTruncationConfig

if typing.TYPE_CHECKING:
  from .thread import Thread


class BeforeToolCallDecision(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  action: typing.Literal["allow", "modify", "block"] = "allow"
  arguments: dict[str, JSONValue] | None = None
  error: JSONValue | None = None


class CompactionOverride(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  cancel: bool = False
  summary: str | None = None
  details: dict[str, JSONValue] | None = None


class AgentExtension:
  """In-process Pi-style extension hook base class with safe no-op defaults."""

  def before_agent_start(
    self, thread: Thread, message: UserMessage
  ) -> UserMessage | None | typing.Awaitable[UserMessage | None]:
    del thread, message
    return None

  def transform_context(
    self, thread: Thread, messages: tuple[Message, ...]
  ) -> tuple[Message, ...] | None | typing.Awaitable[tuple[Message, ...] | None]:
    del thread, messages
    return None

  def before_tool_call(
    self, thread: Thread, call: ToolCall
  ) -> BeforeToolCallDecision | None | typing.Awaitable[BeforeToolCallDecision | None]:
    del thread, call
    return None

  def after_tool_call(
    self, thread: Thread, call: ToolCall, result: ToolResult
  ) -> ToolResult | None | typing.Awaitable[ToolResult | None]:
    del thread, call, result
    return None

  def before_compact(
    self, thread: Thread, plan: CompactionPlan
  ) -> CompactionOverride | None | typing.Awaitable[CompactionOverride | None]:
    del thread, plan
    return None

  def on_event(
    self, thread: Thread, event: AgentEvent
  ) -> object | typing.Awaitable[object]:
    """Receive a private event snapshot inline. Use the control hooks to edit a call."""
    del thread, event
    return None


@dataclass(frozen=True)
class AgentRuntimeConfig:
  truncation: ToolOutputTruncationConfig = ToolOutputTruncationConfig()
  compaction: CompactionConfig = CompactionConfig()
  steering_mode: typing.Literal["one-at-a-time", "all"] = "one-at-a-time"
  follow_up_mode: typing.Literal["one-at-a-time", "all"] = "one-at-a-time"
  extensions: tuple[AgentExtension, ...] = ()
