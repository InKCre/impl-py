from __future__ import annotations

from abc import ABC, abstractmethod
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
  """Serializable Thread snapshot owned by a persistence backend."""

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
  def sync_session_tree(self) -> typing.Self:
    if self.entries:
      branch = get_branch(self.entries, self.leaf_id, validate_all=True)
      messages = validate_thread_message_history(messages_from_branch(branch))
      object.__setattr__(self, "leaf_id", branch[-1].id)
      object.__setattr__(self, "messages", messages)
    elif self.messages:
      validate_thread_message_history(self.messages)
      synthesized = entries_from_messages(self.messages)
      object.__setattr__(self, "entries", synthesized)
      object.__setattr__(self, "leaf_id", synthesized[-1].id)
    elif self.leaf_id is not None:
      raise ValueError(f"Session leaf_id {self.leaf_id!r} does not exist in empty tree")
    return self

  def with_history(
    self,
    entries: tuple[SessionEntry, ...],
    leaf_id: str | None,
    tool_outputs: tuple[StoredToolOutput, ...],
  ) -> ThreadState:
    """Project messages from the selected branch, preserving the definition snapshot."""
    return ThreadState(
      model=self.model,
      tools=self.tools,
      tool_choice=self.tool_choice,
      max_model_calls_per_turn=self.max_model_calls_per_turn,
      context_window_tokens=self.context_window_tokens,
      entries=entries,
      leaf_id=leaf_id,
      tool_outputs=tool_outputs,
    )


class ThreadPersistenceBackend(ABC):
  """Atomic persistence boundary for complete Thread snapshots."""

  @abstractmethod
  async def create(self, state: ThreadState) -> tuple[ThreadID, ThreadState]:
    raise NotImplementedError

  @abstractmethod
  async def read(self, thread_id: ThreadID) -> ThreadState:
    raise NotImplementedError

  @abstractmethod
  async def append(
    self,
    thread_id: ThreadID,
    messages: tuple[Message, ...],
    *,
    tool_outputs: tuple[StoredToolOutput, ...] = (),
  ) -> ThreadState:
    raise NotImplementedError

  @abstractmethod
  async def discard_trailing_incomplete_tool_calls(
    self,
    thread_id: ThreadID,
  ) -> ThreadState:
    raise NotImplementedError

  async def append_entries(
    self,
    thread_id: ThreadID,
    entries: tuple[SessionEntry, ...],
  ) -> ThreadState:
    raise NotImplementedError

  async def set_leaf(
    self,
    thread_id: ThreadID,
    leaf_id: str | None,
  ) -> ThreadState:
    raise NotImplementedError


class InMemoryThreadPersistenceBackend(ThreadPersistenceBackend):
  """Process-local backend preserving atomic Thread message and tree updates."""

  def __init__(self) -> None:
    self._states: dict[ThreadID, ThreadState] = {}

  async def create(self, state: ThreadState) -> tuple[ThreadID, ThreadState]:
    thread_id = uuid.uuid4()
    self._states[thread_id] = state
    return thread_id, state

  async def read(self, thread_id: ThreadID) -> ThreadState:
    return self._get(thread_id)

  def _get(self, thread_id: ThreadID) -> ThreadState:
    try:
      return self._states[thread_id]
    except KeyError as error:
      raise KeyError(f"Thread {thread_id} does not exist") from error

  def _save(self, thread_id: ThreadID, updated: ThreadState) -> ThreadState:
    self._states[thread_id] = updated
    return updated

  async def append(
    self,
    thread_id: ThreadID,
    messages: tuple[Message, ...],
    *,
    tool_outputs: tuple[StoredToolOutput, ...] = (),
  ) -> ThreadState:
    current = self._get(thread_id)
    entries = entries_from_messages(
      messages,
      start_parent_id=current.leaf_id,
      existing=(entry.id for entry in current.entries),
    )
    return self._append(thread_id, current, entries, tool_outputs)

  async def append_entries(
    self,
    thread_id: ThreadID,
    entries: tuple[SessionEntry, ...],
  ) -> ThreadState:
    return self._append(thread_id, self._get(thread_id), entries, ())

  def _append(
    self,
    thread_id: ThreadID,
    current: ThreadState,
    entries: tuple[SessionEntry, ...],
    outputs: tuple[StoredToolOutput, ...],
  ) -> ThreadState:
    if not entries and not outputs:
      return current
    updated = current.with_history(
      current.entries + entries,
      entries[-1].id if entries else current.leaf_id,
      current.tool_outputs + outputs,
    )
    return self._save(thread_id, updated)

  async def set_leaf(self, thread_id: ThreadID, leaf_id: str | None) -> ThreadState:
    current = self._get(thread_id)
    updated = current.with_history(current.entries, leaf_id, current.tool_outputs)
    return self._save(thread_id, updated)

  async def discard_trailing_incomplete_tool_calls(
    self, thread_id: ThreadID
  ) -> ThreadState:
    current = self._get(thread_id)
    last = current.messages[-1] if current.messages else None
    if not isinstance(last, AssistantMessage) or not last.tool_calls:
      return current
    branch = get_branch(current.entries, current.leaf_id)
    pending = next(entry for entry in reversed(branch) if isinstance(entry, MessageEntry))
    if pending.parent_id is not None:
      return await self.set_leaf(thread_id, pending.parent_id)
    if len(current.entries) == 1:
      return self._save(thread_id, current.with_history((), None, current.tool_outputs))

    # None would select the last entry, possibly on a different branch. Start a
    # message-free root without deleting a call needed by its completed descendants.
    reset = CustomEntry(
      id=new_entry_id({entry.id for entry in current.entries}),
      custom_type="discarded_tool_call",
      data=pending.id,
    )
    return self._append(thread_id, current, (reset,), ())
