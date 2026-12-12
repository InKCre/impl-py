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
  messages: tuple[Message, ...]

  @pydantic.field_validator("tools")
  @classmethod
  def unique_tools(cls, value: tuple[FunctionTool, ...]) -> tuple[FunctionTool, ...]:
    tool_ids = tuple(tool.id for tool in value)
    if len(tool_ids) != len(set(tool_ids)):
      raise ValueError("Thread Tool IDs must be unique")
    return value

  @pydantic.field_validator("messages")
  @classmethod
  def closed_or_recoverable_history(cls, value: tuple[Message, ...]) -> tuple[Message, ...]:
    return validate_thread_message_history(value)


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
  ) -> ThreadState:
    raise NotImplementedError

  @abstractmethod
  async def discard_trailing_incomplete_tool_calls(
    self,
    thread_id: ThreadID,
  ) -> ThreadState:
    raise NotImplementedError


class InMemoryThreadPersistenceBackend(ThreadPersistenceBackend):
  """Process-local backend preserving atomic Thread message updates."""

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
    self, thread_id: ThreadID, state: ThreadState, messages: tuple[Message, ...]
  ) -> ThreadState:
    # Each in-memory update runs without yielding, including history validation.
    updated = ThreadState(
      model=state.model,
      tools=state.tools,
      tool_choice=state.tool_choice,
      max_model_calls_per_turn=state.max_model_calls_per_turn,
      messages=messages,
    )
    self._states[thread_id] = updated
    return updated

  async def append(
    self,
    thread_id: ThreadID,
    messages: tuple[Message, ...],
  ) -> ThreadState:
    current = self._get(thread_id)
    return self._replace(thread_id, current, current.messages + messages)

  async def discard_trailing_incomplete_tool_calls(
    self, thread_id: ThreadID
  ) -> ThreadState:
    current = self._get(thread_id)
    last = current.messages[-1] if current.messages else None
    if isinstance(last, AssistantMessage) and last.tool_calls:
      return self._replace(thread_id, current, current.messages[:-1])
    return current
