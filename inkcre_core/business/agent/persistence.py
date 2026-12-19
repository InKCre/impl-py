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
  validate_message_history,
)

from .session import (
  MessageEntry,
  SessionEntry,
  branch_messages,
  entries_from_messages,
  get_branch,
  new_entry_id,
  validate_session_tree,
)

from .truncation import StoredToolOutput


ThreadID: typing.TypeAlias = uuid.UUID


def validate_thread_message_history(value: typing.Iterable[Message]) -> tuple[Message, ...]:
  """Allow strict history plus one recoverable trailing ToolCall message."""
  messages = tuple(value)
  if messages and isinstance(messages[-1], AssistantMessage) and messages[-1].tool_calls:
    validate_message_history(messages[:-1])
    return messages
  return validate_message_history(messages)


class ThreadState(pydantic.BaseModel):
  """Serializable Thread snapshot owned by a persistence backend."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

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
    tool_ids = tuple(tool.id for tool in value)
    if len(tool_ids) != len(set(tool_ids)):
      raise ValueError("Thread Tool IDs must be unique")
    return value

  @pydantic.model_validator(mode="after")
  def sync_session_tree(self) -> typing.Self:
    if self.entries:
      resolved_leaf = validate_session_tree(self.entries, self.leaf_id)
      projected = branch_messages(self.entries, resolved_leaf)
      validate_thread_message_history(projected)
      object.__setattr__(self, "leaf_id", resolved_leaf)
      object.__setattr__(self, "messages", projected)
    elif self.messages:
      validate_thread_message_history(self.messages)
      synthesized = entries_from_messages(self.messages)
      object.__setattr__(self, "entries", synthesized)
      object.__setattr__(self, "leaf_id", synthesized[-1].id)
    elif self.leaf_id is not None:
      raise ValueError(f"Session leaf_id {self.leaf_id!r} does not exist in empty tree")
    return self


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

  def _replace(
    self,
    thread_id: ThreadID,
    state: ThreadState,
    *,
    entries: tuple[SessionEntry, ...],
    leaf_id: str | None,
    new_tool_outputs: tuple[StoredToolOutput, ...] = (),
  ) -> ThreadState:
    updated = ThreadState(
      model=state.model,
      tools=state.tools,
      tool_choice=state.tool_choice,
      max_model_calls_per_turn=state.max_model_calls_per_turn,
      entries=entries,
      leaf_id=leaf_id,
      tool_outputs=state.tool_outputs + new_tool_outputs,
      context_window_tokens=state.context_window_tokens,
    )
    self._states[thread_id] = updated
    return updated

  async def append(
    self,
    thread_id: ThreadID,
    messages: tuple[Message, ...],
    *,
    tool_outputs: tuple[StoredToolOutput, ...] = (),
  ) -> ThreadState:
    if not messages and not tool_outputs:
      return self._get(thread_id)
    current = self._get(thread_id)
    existing_ids = {entry.id for entry in current.entries}
    parent_id = current.leaf_id
    new_entries: list[SessionEntry] = []
    for message in messages:
      entry_id = new_entry_id(existing_ids)
      existing_ids.add(entry_id)
      new_entries.append(MessageEntry(id=entry_id, parent_id=parent_id, message=message))
      parent_id = entry_id
    return self._replace(
      thread_id,
      current,
      entries=current.entries + tuple(new_entries),
      leaf_id=parent_id,
      new_tool_outputs=tool_outputs,
    )

  async def append_entries(
    self,
    thread_id: ThreadID,
    entries: tuple[SessionEntry, ...],
  ) -> ThreadState:
    if not entries:
      return self._get(thread_id)
    current = self._get(thread_id)
    return self._replace(
      thread_id,
      current,
      entries=current.entries + entries,
      leaf_id=entries[-1].id,
    )

  async def set_leaf(
    self,
    thread_id: ThreadID,
    leaf_id: str | None,
  ) -> ThreadState:
    current = self._get(thread_id)
    return self._replace(
      thread_id,
      current,
      entries=current.entries,
      leaf_id=leaf_id,
    )

  async def discard_trailing_incomplete_tool_calls(
    self, thread_id: ThreadID
  ) -> ThreadState:
    current = self._get(thread_id)
    branch = get_branch(current.entries, current.leaf_id)
    for entry in reversed(branch):
      if isinstance(entry, MessageEntry):
        if isinstance(entry.message, AssistantMessage) and entry.message.tool_calls:
          if entry.parent_id is None:
            has_other_children = any(
              other.id != entry.id and other.parent_id == entry.id
              for other in current.entries
            )
            remaining = (
              current.entries
              if has_other_children
              else tuple(other for other in current.entries if other.id != entry.id)
            )
            return self._replace(
              thread_id,
              current,
              entries=remaining,
              leaf_id=None,
            )
          return self._replace(
            thread_id,
            current,
            entries=current.entries,
            leaf_id=entry.parent_id,
          )
        break
    return current
