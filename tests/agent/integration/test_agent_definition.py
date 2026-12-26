"""Real PostgreSQL proof for Agent definitions and AgentManager snapshots."""

import datetime

import pydantic
import pytest
import sqlalchemy
import sqlalchemy.exc

from inkcre_core.business.agent import (
  AgentManager,
  InMemoryThreadPersistenceBackend,
  TurnTermination,
)
from inkcre_core.business.ai import AIManager
from tests.database import TestSession
from inkcre_core.schemas import AgentDefinitionModel
from inkcre_core.schemas.agent import AgentUpdateForm
from inkcre_core.schemas.ai import (
  AssistantMessage,
  ChatCapability,
  JSONValue,
  NamedToolChoice,
  SystemMessage,
  TextContentPart,
  UserMessage,
)


pytestmark = pytest.mark.database


class _ProbeInput(pydantic.BaseModel):
  value: int


class _IntegrationAgentManager(AgentManager):
  _TOOLS = {}
  _persistence = InMemoryThreadPersistenceBackend()


@_IntegrationAgentManager.tool("alpha", description="Return a probe value")
async def _alpha(input: _ProbeInput) -> JSONValue:
  return {"value": input.value}


@_IntegrationAgentManager.tool("zeta", description="Return another probe value")
async def _zeta(input: _ProbeInput) -> JSONValue:
  return {"value": input.value}


async def test_agent_definition_round_trip_and_active_thread_snapshot(
  monkeypatch, create_model, seed_record
):
  model = create_model(
    ChatCapability(
      input_modalities=("text",),
      output_modalities=("text",),
      features=("tool_calling",),
      context_window_tokens=2_048,
    ),
  )
  agent_id = seed_record(
    AgentDefinitionModel(
      name="Integration Agent",
      system_prompt="Original system prompt",
      tools=("zeta", "alpha"),
      tool_choice=NamedToolChoice(tool="alpha"),
      model=model.id,
      max_model_calls_per_turn=2,
    )
  ).id
  assert agent_id is not None
  with TestSession() as db:
    agent = db.get(AgentDefinitionModel, agent_id)
    assert agent is not None
    assert agent.tools == ("alpha", "zeta")
    assert isinstance(agent.tool_choice, NamedToolChoice)
    assert agent.tool_choice.tool == "alpha"
    assert agent.created_at.tzinfo is not None
    previous_updated_at = agent.updated_at
    agent.name = "Updated Integration Agent"
    db.add(agent)
    db.commit()
    db.refresh(agent)
    assert isinstance(agent.updated_at, datetime.datetime)
    assert agent.updated_at > previous_updated_at

  update = _IntegrationAgentManager.update_definition
  with pytest.raises(pydantic.ValidationError) as error:
    await update(agent_id, AgentUpdateForm(tools=("alpha", "alpha")))
  assert error.value.errors()[0]["loc"] == ("tools",)
  cleared = await update(agent_id, AgentUpdateForm(tools=(), tool_choice=None))
  assert cleared.tools == () and cleared.tool_choice is None
  choice = NamedToolChoice(tool="alpha")
  await update(agent_id, AgentUpdateForm(tool_choice=choice))
  edited = await update(agent_id, AgentUpdateForm(tools=("zeta", "alpha")))
  assert edited.tools == ("alpha", "zeta") and edited.tool_choice == choice

  async def chat(_cls, model, messages, tools, tool_choice):
    assert [tool.id for tool in tools] == ["alpha", "zeta"]
    assert isinstance(tool_choice, NamedToolChoice)
    return AssistantMessage(content="complete")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
  thread = await _IntegrationAgentManager.run(
    agent_id,
    UserMessage(content=(TextContentPart(text="initial input"),)),
  )
  assert thread.context_window_tokens == 2_048
  persisted = await _IntegrationAgentManager._persistence.read(thread.id)
  assert persisted.context_window_tokens == 2_048
  assert thread.current_turn is not None
  assert await thread.current_turn == TurnTermination.COMPLETED
  assert isinstance(thread.messages[0], SystemMessage)
  assert thread.messages[0].content == "Original system prompt"
  assert [message.type for message in thread.messages] == [
    "system",
    "user",
    "assistant",
  ]

  with TestSession() as db:
    stored_agent = db.get(AgentDefinitionModel, agent_id)
    assert stored_agent is not None
    model_id = stored_agent.model
    with pytest.raises(sqlalchemy.exc.IntegrityError):
      db.connection().execute(
        sqlalchemy.text(
          "INSERT INTO inkcre.agents "
          "(name, system_prompt, tools, model, max_model_calls_per_turn) "
          "VALUES ('invalid', 'prompt', '{}', :model, 0)"
        ),
        {"model": model_id},
      )
    db.rollback()
