from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
import inspect
import typing

import pydantic

from inkcre_core.utils.pagination import name_page
from inkcre_core.business.ai import AIManager, requirements
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.agent import AgentID, AgentForm, AgentTools, AgentUpdateForm
from inkcre_core.schemas.ai import ChatCapability, FunctionTool, SystemMessage, UserMessage

from inkcre_core.persistence.agent.uow import agent_uow
from inkcre_core.validation import input_path

from .contracts import (
  AgentNotFoundError,
  AgentToolBindingError,
  AgentToolHandler,
  AgentToolInputModelFactory,
  BoundAgentTool,
  DuplicateAgentToolRegistrationError,
  MissingAgentToolError,
)
from .hooks import AgentRuntimeConfig
from .persistence import (
  InMemoryThreadPersistenceBackend,
  ThreadPersistenceBackend,
  ThreadState,
)
from .thread import Thread
from .debug import trace


_AGENT_TOOLS = pydantic.TypeAdapter(AgentTools)
HandlerT = typing.TypeVar("HandlerT", bound=typing.Callable[..., object])


@dataclass
class _ToolRegistration:
  _template: tuple[FunctionTool, type[pydantic.BaseModel]] | None = field(
    init=False, default=None
  )

  handler: AgentToolHandler
  description: str | typing.Callable[[], str]
  input_model: type[pydantic.BaseModel]
  cache_by_input_model: bool
  input_model_factory: AgentToolInputModelFactory | None
  truncate_output: bool = True

  @cached_property
  def resolved_description(self) -> str:
    return self.description() if callable(self.description) else self.description

  def prepare(self, tool_id: str) -> tuple[FunctionTool, type[pydantic.BaseModel]]:
    model = self.input_model
    if self.input_model_factory is not None:
      model = self.input_model_factory()
      if not isinstance(model, type) or not issubclass(model, pydantic.BaseModel):
        raise AgentToolBindingError(
          f"Agent Tool {tool_id!r} did not produce a Pydantic input model"
        )
    previous = self._template
    if previous is not None and previous[1] is model:
      return previous
    definition = FunctionTool(
      id=tool_id,
      description=self.resolved_description,
      input_schema=model.model_json_schema(),
    )
    prepared = definition, model
    if self.input_model_factory is None or self.cache_by_input_model:
      self._template = prepared
    return prepared

  def resolve(self, tool_id: str) -> tuple[FunctionTool, type[pydantic.BaseModel]]:
    definition, model = self.prepare(tool_id)
    # Frozen FunctionTools still contain a caller-owned mutable JSON tree.
    return definition.model_copy(deep=True), model

  def bind(self, tool_id: str) -> BoundAgentTool:
    definition, model = self.resolve(tool_id)
    return BoundAgentTool(
      definition,
      model,
      self.handler,
      truncate_output=self.truncate_output,
    )


class AgentManager:
  """Agent-definition execution and peer-local exact Tool registry."""

  _TOOLS: dict[str, _ToolRegistration] = {}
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
      for key in form.model_fields_set:
        value = getattr(form, key)
        if key == "tools":
          with input_path("tools"):
            value = _AGENT_TOOLS.validate_python(form.tools)
        setattr(record, key, value)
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
    ids, after = name_page(cls._TOOLS, limit, cursor, str)
    return [
      {"id": key, "description": cls._TOOLS[key].resolved_description} for key in ids
    ], after

  @classmethod
  def _registration(cls, tool_id: str) -> _ToolRegistration:
    registration = cls._TOOLS.get(tool_id)
    if registration is None:
      raise MissingAgentToolError(f"Agent Tool {tool_id!r} is not registered")
    return registration

  @classmethod
  def get_tool(cls, tool_id: str) -> FunctionTool:
    definition, _ = cls._registration(tool_id).resolve(tool_id)
    return definition

  @classmethod
  async def can_execute(cls, agent_id: AgentID, input_modality: str) -> bool:
    """Return static local eligibility for one Agent and canonical input modality."""
    definition = await cls.get_definition(agent_id)
    if definition is None:
      return False
    try:
      for key in definition.tools:
        cls._registration(key).prepare(key)
    except MissingAgentToolError:
      return False
    return await AIManager.can_execute(
      definition.model,
      requirements.chat(
        input_modality,
        has_tools=bool(definition.tools),
        tool_choice=definition.tool_choice,
      ),
    )

  @classmethod
  def tool(
    cls,
    tool_id: str,
    *,
    description: str | typing.Callable[[], str],
    cache_by_input_model: bool = False,
    input_model_factory: AgentToolInputModelFactory | None = None,
    truncate_output: bool = True,
  ) -> typing.Callable[[HandlerT], HandlerT]:
    """Register a Tool and return its handler unchanged.

    Set cache_by_input_model only if a schema change always produces a new model class.
    """
    if not tool_id:
      raise AgentToolBindingError("Agent Tool ID must not be empty")

    def decorator(handler: HandlerT) -> HandlerT:
      parameters = tuple(inspect.signature(handler).parameters)
      if len(parameters) != 1:
        raise AgentToolBindingError(
          f"Agent Tool {tool_id!r} handler must accept exactly one input model"
        )
      annotation = typing.get_type_hints(handler).get(parameters[0])
      if not isinstance(annotation, type) or not issubclass(annotation, pydantic.BaseModel):
        raise AgentToolBindingError(
          f"Agent Tool {tool_id!r} input must be annotated with a Pydantic model"
        )

      existing = cls._TOOLS.get(tool_id)
      if existing is not None:
        if (
          existing.handler is handler
          and existing.description == description
          and existing.cache_by_input_model == cache_by_input_model
          and existing.input_model_factory is input_model_factory
          and existing.truncate_output is truncate_output
        ):
          return handler
        raise DuplicateAgentToolRegistrationError(
          f"Agent Tool {tool_id!r} is already registered"
        )

      cls._TOOLS[tool_id] = _ToolRegistration(
        cache_by_input_model=cache_by_input_model,
        handler=typing.cast(AgentToolHandler, handler),
        description=description,
        input_model=annotation,
        input_model_factory=input_model_factory,
        truncate_output=truncate_output,
      )
      return handler

    return decorator

  @classmethod
  async def create_thread(
    cls,
    agent_id: AgentID,
    *,
    runtime: AgentRuntimeConfig | None = None,
  ) -> Thread:
    """Create one idle Thread from a persisted Agent definition snapshot."""
    definition = await cls.get_definition(agent_id)
    if definition is None:
      raise AgentNotFoundError(f"Agent {agent_id} does not exist")

    bound_tools = cls._bind_tools(definition.tools)
    model = await AIManager.get_model(definition.model)
    capabilities = model.capabilities if model is not None else ()
    context_window_tokens = next(
      (
        capability.context_window_tokens
        for capability in capabilities
        if isinstance(capability, ChatCapability)
      ),
      None,
    )
    state = ThreadState(
      model=definition.model,
      context_window_tokens=context_window_tokens,
      tools=tuple(tool.definition for tool in bound_tools),
      tool_choice=definition.tool_choice,
      max_model_calls_per_turn=definition.max_model_calls_per_turn,
      messages=(SystemMessage(content=definition.system_prompt),),
    )
    thread_id, persisted = await cls._persistence.create(state)
    trace(
      "agent.thread.created",
      thread_id,
      agent_id=agent_id,
      agent_name=definition.name,
      state=persisted,
    )
    return Thread(thread_id, persisted, cls._persistence, bound_tools, runtime=runtime)

  @classmethod
  async def run(
    cls,
    agent_id: AgentID,
    initial_message: UserMessage,
    *,
    runtime: AgentRuntimeConfig | None = None,
  ) -> Thread:
    """Create one active Thread from a persisted Agent definition snapshot."""
    thread = await cls.create_thread(agent_id, runtime=runtime)
    thread.start_turn(initial_message)
    return thread

  @classmethod
  def _bind_tools(cls, tool_ids: tuple[str, ...]) -> tuple[BoundAgentTool, ...]:
    bound: list[BoundAgentTool] = []
    for key in tool_ids:
      registration = cls._TOOLS.get(key)
      if registration is None:
        raise MissingAgentToolError(f"Agent definition references unavailable Tool {key!r}")
      bound.append(registration.bind(key))
    return tuple(bound)
