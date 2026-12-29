from __future__ import annotations

import typing
import uuid

import pydantic

from inkcre_core.schemas.ai import (
  AIModelID,
  AssistantMessage,
  FunctionTool,
  Message,
  ToolChoice,
  validate_tool_pairs,
)

from .session import (
  CustomEntry,
  build_llm_messages,
  MessageEntry,
  SessionEntry,
  entries_from_messages,
  get_branch,
  messages_from_branch,
  new_entry_id,
)

from .truncation import StoredToolOutput


ThreadID: typing.TypeAlias = uuid.UUID


def validate_thread_message_history(value: typing.Iterable[Message]) -> tuple[Message, ...]:
  """Allow strict history plus one recoverable trailing ToolCall message."""
  return validate_tool_pairs(tuple(value), allow_pending=True)


class ThreadState(pydantic.BaseModel, extra="forbid", frozen=True):
  """Immutable snapshot for one task. Old snapshots may also contain inactive branches."""

  model: AIModelID
  tools: tuple[FunctionTool, ...]
  tool_choice: ToolChoice | None
  max_model_calls_per_turn: int = pydantic.Field(gt=0)
  messages: tuple[Message, ...] = ()
  entries: tuple[SessionEntry, ...] = ()
  leaf_id: str | None = None
  tool_outputs: tuple[StoredToolOutput, ...] = ()
  context_window_tokens: int | None = pydantic.Field(default=None, ge=1_024)

  @pydantic.field_validator("tool_outputs")
  @classmethod
  def unique_tool_outputs(
    cls, value: tuple[StoredToolOutput, ...]
  ) -> tuple[StoredToolOutput, ...]:
    if len(value) != len({output.output_id for output in value}):
      raise ValueError("Thread tool output IDs must be unique")
    return value

  @pydantic.field_validator("tools")
  @classmethod
  def unique_tools(cls, value: tuple[FunctionTool, ...]) -> tuple[FunctionTool, ...]:
    if len({tool.id for tool in value}) != len(value):
      raise ValueError("Thread Tool IDs must be unique")
    return value

  @pydantic.model_validator(mode="after")
  def validate_history(self) -> typing.Self:
    if self.entries:
      branch = get_branch(self.entries, self.leaf_id, validate_all=True)
      messages = validate_thread_message_history(messages_from_branch(branch))
      object.__setattr__(self, "leaf_id", branch[-1].id)
      object.__setattr__(self, "messages", messages)
    elif self.leaf_id is not None:
      raise ValueError(f"Session leaf_id {self.leaf_id!r} does not exist in empty tree")
    else:
      validate_thread_message_history(self.messages)
    return self

  def model_messages(self) -> tuple[Message, ...]:
    """Read the current context, applying any summary saved by an older thread."""
    if self.entries:
      return build_llm_messages(self.entries, self.leaf_id)
    return validate_tool_pairs(self.messages)

  def with_history(
    self,
    entries: tuple[SessionEntry, ...],
    leaf_id: str | None,
    tool_outputs: tuple[StoredToolOutput, ...],
    *,
    messages: tuple[Message, ...] = (),
  ) -> ThreadState:
    """New tasks use messages only. Continue an imported tree in its original format."""
    return ThreadState(
      model=self.model,
      tools=self.tools,
      tool_choice=self.tool_choice,
      max_model_calls_per_turn=self.max_model_calls_per_turn,
      context_window_tokens=self.context_window_tokens,
      messages=messages,
      entries=entries,
      leaf_id=leaf_id,
      tool_outputs=tool_outputs,
    )

  def append(
    self, first: Message, *rest: Message, outputs: tuple[StoredToolOutput, ...] = ()
  ) -> ThreadState:
    if not self.entries:
      return self.with_history(
        (), None, self.tool_outputs + outputs, messages=(*self.messages, first, *rest)
      )
    entries = entries_from_messages(
      (first, *rest), start_parent_id=self.leaf_id, existing=(e.id for e in self.entries)
    )
    return self.with_history(
      self.entries + entries, entries[-1].id, self.tool_outputs + outputs
    )

  def discard_pending_call(self) -> ThreadState:
    """A saved snapshot can end midway through an old tool batch."""
    last = self.messages[-1] if self.messages else None
    if not isinstance(last, AssistantMessage) or not last.tool_calls:
      return self
    if not self.entries:
      return self.with_history((), None, self.tool_outputs, messages=self.messages[:-1])
    branch = get_branch(self.entries, self.leaf_id)
    pending = next(entry for entry in reversed(branch) if isinstance(entry, MessageEntry))
    if pending.parent_id is not None:
      return self.with_history(self.entries, pending.parent_id, self.tool_outputs)
    if len(self.entries) == 1:
      return self.with_history((), None, self.tool_outputs)

    # None selects the last entry, which could belong to a different branch.
    reset = CustomEntry(
      id=new_entry_id({entry.id for entry in self.entries}),
      custom_type="discarded_tool_call",
      data=pending.id,
    )
    return self.with_history((*self.entries, reset), reset.id, self.tool_outputs)
