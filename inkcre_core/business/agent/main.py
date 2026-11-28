"""Persisted Agent definition loading and exact Tool registry binding."""

from __future__ import annotations

import typing

from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.agent import AgentID, AgentForm, AgentUpdateForm
from inkcre_core.schemas.ai import FunctionTool, SystemMessage, UserMessage

from inkcre_core.persistence.agent.uow import agent_uow

from .bootstrap import core_agent_tools
from .contracts import (
  AgentNotFoundError,
  AgentToolBindingError,
  AgentToolInputModelFactory,
  AgentToolRegistration,
  BoundAgentTool,
  DuplicateAgentToolRegistrationError,
  MissingAgentToolError,
)
from .persistence import (
  InMemoryThreadPersistenceBackend,
  ThreadPersistenceBackend,
  ThreadState,
)
from .thread import Thread
from .debug import trace


HandlerT = typing.TypeVar("HandlerT", bound=typing.Callable[..., typing.Any])


class AgentManager:
  """Agent-definition execution and peer-local exact Tool registry."""

  _TOOLS: dict[str, AgentToolRegistration] = {}
  _persistence: ThreadPersistenceBackend = InMemoryThreadPersistenceBackend()

  @classmethod
  async def get_definition(cls, agent_id: AgentID) -> AgentDefinitionModel | None:
    async with agent_uow() as agents:
      return await agents.get(agent_id)

  @classmethod
  async def list_definitions(
    cls, *, limit: int | None = None, cursor: int | None = None
  ) -> tuple[list[AgentDefinitionModel], int | None]:
    async with agent_uow() as agents:
      return await agents.list(limit=limit, cursor=cursor)

  @classmethod
  async def create_definition(cls, form: AgentForm) -> AgentDefinitionModel:
    async with agent_uow() as agents:
      record = await agents.create(form)
    return record

  @classmethod
  async def update_definition(
    cls, agent_id: AgentID, form: AgentUpdateForm
  ) -> AgentDefinitionModel:
    async with agent_uow() as agents:
      record = await agents.get(agent_id, for_update=True)
      if record is None:
        raise AgentNotFoundError(f"Agent {agent_id} does not exist")
      changes = form.model_dump(exclude_unset=True)
      candidate = AgentForm.model_validate(
        {**{field: getattr(record, field) for field in AgentForm.model_fields}, **changes}
      )
      for field in changes:
        setattr(record, field, getattr(candidate, field))
      await agents.save(record)
    return record

  @classmethod
  async def delete_definition(cls, agent_id: AgentID) -> bool:
    async with agent_uow() as agents:
      record = await agents.get(agent_id)
      if record is None:
        return False
      await agents.delete(record)
    return True

  @classmethod
  def list_tools(
    cls, *, limit: int | None = None, cursor: str | None = None
  ) -> tuple[list[dict[str, str]], str | None]:
    catalog = {**core_agent_tools(), **cls._TOOLS}
    ids = sorted(key for key in catalog if cursor is None or key > cursor)
    more = limit is not None and len(ids) > limit
    ids = ids[:limit]
    return [{"id": key, "description": catalog[key].description} for key in ids], ids[
      -1
    ] if more else None

  @classmethod
  def get_tool(cls, tool_id: str) -> FunctionTool:
    registration = cls._tool_registration(tool_id)
    if registration is None:
      raise MissingAgentToolError(f"Agent Tool {tool_id!r} is not registered")
    return registration.bind().definition

  @classmethod
  async def can_execute(cls, agent_id: AgentID, input_modality: str) -> bool:
    """Return static local eligibility for one Agent and canonical input modality."""
    definition = await cls.get_definition(agent_id)
    if definition is None:
      return False
    try:
      cls._bind_tools(definition.tools)
    except MissingAgentToolError:
      return False
    requires_tools = bool(definition.tools) or definition.tool_choice is not None
    return await AIManager.can_execute(
      definition.model,
      AIExecutionRequirement(
        capability="chat",
        input_modalities=frozenset({"text", input_modality}),
        output_modalities=frozenset({"text"}),
        features=frozenset({"tool_calling"}) if requires_tools else frozenset(),
        tool_choice=definition.tool_choice,
      ),
    )

  @classmethod
  def tool(
    cls,
    tool_id: str,
    *,
    description: str,
    input_model_factory: AgentToolInputModelFactory | None = None,
  ) -> typing.Callable[[HandlerT], HandlerT]:
    """Register one function as a typed Agent Tool and return it unchanged."""
    if not tool_id:
      raise AgentToolBindingError("Agent Tool ID must not be empty")

    def decorator(handler: HandlerT) -> HandlerT:
      registration = AgentToolRegistration.from_handler(
        handler, tool_id, description=description, input_model_factory=input_model_factory
      )
      existing = cls._tool_registration(tool_id)
      if existing is not None:
        if (
          existing.handler is handler
          and existing.description == description
          and existing.input_model_factory is input_model_factory
        ):
          return handler
        raise DuplicateAgentToolRegistrationError(
          f"Agent Tool {tool_id!r} is already registered"
        )

      cls._TOOLS[tool_id] = registration
      return handler

    return decorator

  @classmethod
  async def run(cls, agent_id: AgentID, initial_message: UserMessage) -> Thread:
    """Create one active Thread from a persisted Agent definition snapshot."""
    definition = await cls.get_definition(agent_id)
    if definition is None:
      raise AgentNotFoundError(f"Agent {agent_id} does not exist")

    bound_tools = cls._bind_tools(definition.tools)
    state = ThreadState(
      model=definition.model,
      tools=tuple(tool.definition for tool in bound_tools),
      tool_choice=definition.tool_choice,
      max_model_calls_per_turn=definition.max_model_calls_per_turn,
      messages=(SystemMessage(content=definition.system_prompt),),
    )
    thread_id, persisted = await cls._persistence.create(state)
    await trace(
      "agent.thread.created",
      thread_id,
      agent_id=agent_id,
      agent_name=definition.name,
      state=persisted,
    )
    thread = Thread(thread_id, persisted, cls._persistence, bound_tools)
    thread.start_turn(initial_message)
    return thread

  @classmethod
  def _tool_registration(cls, tool_id: str) -> AgentToolRegistration | None:
    return cls._TOOLS.get(tool_id) or core_agent_tools().get(tool_id)

  @classmethod
  def _bind_tools(cls, tool_ids: tuple[str, ...]) -> tuple[BoundAgentTool, ...]:
    bound: list[BoundAgentTool] = []
    for tool_id in tool_ids:
      registration = cls._tool_registration(tool_id)
      if registration is None:
        raise MissingAgentToolError(
          f"Agent definition references unavailable Tool {tool_id!r}"
        )
      bound.append(registration.bind())
    return tuple(bound)
