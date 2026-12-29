from __future__ import annotations

from dataclasses import dataclass
import inspect
import typing

import pydantic

from inkcre_core.utils.pagination import name_page
from inkcre_core.business.ai import AIManager, requirements
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.agent import AgentID, AgentForm, AgentTools, AgentUpdateForm
from inkcre_core.schemas.ai import FunctionTool, SystemMessage, UserMessage

from inkcre_core.persistence.agent.uow import agent_read_uow, agent_uow
from inkcre_core.validation import input_path

from .contracts import (
  AgentNotFoundError,
  AgentToolBindingError,
  AgentToolHandler,
  BoundAgentTool,
  DuplicateAgentToolRegistrationError,
  MissingAgentToolError,
)
from .persistence import ThreadState
from .thread import AgentRuntimeConfig, Thread
from .debug import trace


_AGENT_TOOLS = pydantic.TypeAdapter(AgentTools)
HandlerT = typing.TypeVar("HandlerT", bound=AgentToolHandler)


@dataclass(frozen=True)
class _ToolRegistration[Input: pydantic.BaseModel]:
  name: str
  handler: AgentToolHandler[Input]
  description: str | typing.Callable[[], str]
  input_model: type[Input]
  truncate_output: bool
  schema: dict[str, pydantic.JsonValue]

  def describe(self) -> str:
    return self.description() if callable(self.description) else self.description

  def bind(self) -> BoundAgentTool[Input]:
    definition = FunctionTool(
      id=self.name, description=self.describe(), input_schema=self.schema
    )
    return BoundAgentTool(definition, self.input_model, self.handler, self.truncate_output)


class AgentManager:
  """Agent-definition execution and peer-local exact Tool registry."""

  _TOOLS: dict[str, _ToolRegistration] = {}

  @classmethod
  async def get_definition(cls, agent_id: AgentID) -> AgentDefinitionModel | None:
    async with agent_read_uow() as agents:
      return await agents.get(agent_id)

  @classmethod
  async def list_definitions(
    cls, *, limit: int | None = None, cursor: int | None = None
  ) -> tuple[list[AgentDefinitionModel], int | None]:
    async with agent_read_uow() as agents:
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
    return [{"id": key, "description": cls._TOOLS[key].describe()} for key in ids], after

  @classmethod
  def _registration(cls, tool_id: str) -> _ToolRegistration:
    registration = cls._TOOLS.get(tool_id)
    if registration is None:
      raise MissingAgentToolError(f"Agent Tool {tool_id!r} is not registered")
    return registration

  @classmethod
  def get_tool(cls, tool_id: str) -> FunctionTool:
    return cls._registration(tool_id).bind().definition

  @classmethod
  async def can_execute(cls, agent_id: AgentID, input_modality: str) -> bool:
    """Return static local eligibility for one Agent and canonical input modality."""
    definition = await cls.get_definition(agent_id)
    if definition is None:
      return False
    try:
      for key in definition.tools:
        cls._registration(key)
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
    truncate_output: bool = True,
  ) -> typing.Callable[[HandlerT], HandlerT]:
    """Register a Tool whose sole input model describes the call."""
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

      entry = _ToolRegistration(
        tool_id,
        handler,
        description,
        annotation,
        truncate_output,
        annotation.model_json_schema(),
      )
      if existing := cls._TOOLS.get(tool_id):
        if existing != entry:
          raise DuplicateAgentToolRegistrationError(
            f"Agent Tool {tool_id!r} is already registered"
          )
      else:
        cls._TOOLS[tool_id] = entry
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
    async with agent_read_uow() as agents:
      inputs = await agents.thread_inputs(agent_id)
    if inputs is None:
      raise AgentNotFoundError(f"Agent {agent_id} does not exist")
    definition, capabilities = inputs
    bound_tools = cls._bind_tools(definition.tools)
    state = ThreadState(
      model=definition.model,
      context_window_tokens=next(
        (item.context_window_tokens for item in capabilities if item.type == "chat"), None
      ),
      tools=tuple(tool.definition for tool in bound_tools),
      tool_choice=definition.tool_choice,
      max_model_calls_per_turn=definition.max_model_calls_per_turn,
      messages=(SystemMessage(content=definition.system_prompt),),
    )
    thread = Thread(state, bound_tools, runtime=runtime)
    trace(
      "agent.thread.created",
      thread.id,
      agent_id=agent_id,
      agent_name=definition.name,
      state=state,
    )
    return thread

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
    return tuple(cls._registration(key).bind() for key in tool_ids)
