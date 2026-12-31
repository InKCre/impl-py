from contextlib import nullcontext
import inspect
from unittest.mock import AsyncMock

import pydantic
import pytest

from inkcre_core.business.agent import (
  AgentManager,
  ToolExecutionError,
  register_core_agent_tools,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  TextResolver,
)
from inkcre_core.schemas.agent import AgentDefinitionModel


async def test_eligibility_follows_current_model_and_tool_availability(monkeypatch):
  class Local(AgentManager):
    _TOOLS = {}

  class Input(pydantic.BaseModel):
    query: str

  @Local.tool("search", description="Search")
  def search(input: Input) -> str:
    return input.query

  agent = AgentDefinitionModel(
    name="probe", system_prompt="", tools=("search",), model=1, max_model_calls_per_turn=1
  )
  monkeypatch.setattr(Local, "get_definition", AsyncMock(return_value=agent))
  monkeypatch.setattr(AIManager, "can_execute", AsyncMock(return_value=True))

  assert await Local.can_execute(1, "text")
  monkeypatch.setattr(AIManager, "can_execute", AsyncMock(return_value=False))
  assert not await Local.can_execute(1, "text")
  monkeypatch.setattr(AIManager, "can_execute", AsyncMock(return_value=True))
  agent.tools = ("missing",)
  assert not await Local.can_execute(1, "text")


async def test_bound_tools_discover_active_drafts_at_call_time(
  monkeypatch, application_core_scope
):
  register_core_agent_tools()
  monkeypatch.setattr(
    ResolverManager, "RESOLVER_CLS", {TextResolver.__rsotype__: TextResolver}
  )
  schema, draft, resolver = AgentManager._bind_tools(
    ("get_draft_graph_schema", "draft_graph", "resolver")
  )
  resolver.definition.input_schema.clear()
  assert AgentManager.get_tool("resolver").input_schema

  from inkcre_core.business.info_base.resolver import Resolver
  from inkcre_core.business.info_base.resolver.text import TextDraftInput

  class ReadOnly(Resolver[str, str], rso_type="test.read.v1"):
    draft_description = "Legacy"
    draft_input_model = TextDraftInput

  class Plugin(ReadOnly, rso_type="test.draft.v1"):
    create_graph = TextResolver.create_graph

  async def discover():
    ids = [Plugin.__rsotype__, ReadOnly.__rsotype__, TextResolver.__rsotype__]
    result = schema.handler(schema.input_model.model_validate({"resolver_types": ids}))
    assert inspect.isawaitable(result)
    return await result

  described = await discover()
  assert [row["resolver_type"] for row in described["resolvers"]] == [
    Plugin.__rsotype__,
    TextResolver.__rsotype__,
  ]
  assert described["missing_resolvers"] == [ReadOnly.__rsotype__]
  request = draft.input_model.model_validate(
    {"resolver_type": Plugin.__rsotype__, "input": {"text": "sample"}}
  )
  monkeypatch.setattr(
    application_core_scope, "admit", lambda owner: nullcontext(owner is not Plugin)
  )
  assert Plugin.__rsotype__ in (await discover())["missing_resolvers"]
  result = draft.handler(request)
  assert inspect.isawaitable(result)
  with pytest.raises(ToolExecutionError) as failure:
    await result
  assert failure.value.content == {"error": "resolver_unavailable"}


async def test_draft_reloads_the_same_id_without_passing_the_old_plugins_model(monkeypatch):
  from inkcre_core.business.info_base.resolver.markdown import MarkdownResolver

  register_core_agent_tools()
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  ResolverManager.register_resolver(TextResolver)
  (draft,) = AgentManager._bind_tools(("draft_graph",))
  previous = draft.input_model.model_validate(
    {"resolver_type": TextResolver.__rsotype__, "input": {"text": "sample"}}
  )
  ResolverManager.RESOLVER_CLS.clear()

  class Replacement(MarkdownResolver, rso_type=TextResolver.__rsotype__):
    pass

  result = draft.handler(previous)
  assert inspect.isawaitable(result)
  assert (await result)["blocks"][0]["content"] == "sample"

  class Changed(pydantic.BaseModel):
    title: str

  monkeypatch.setattr(Replacement, "draft_input_model", Changed)
  result = draft.handler(previous)
  assert inspect.isawaitable(result)
  with pytest.raises(ToolExecutionError) as failure:
    await result
  assert failure.value.content == {
    "error": "invalid_resolver_input",
    "input_schema": Changed.model_json_schema(),
  }


async def test_agent_binds_feature_query_and_read_only_retrieval_program(monkeypatch):
  from uuid import UUID
  from inkcre_core.schemas.retrieval_program import RetrievalProgramResult

  async def run_script(request):
    assert request.script == "21 * 2"
    return RetrievalProgramResult(value=42, session=UUID(int=1))

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.run_retrieval_program", run_script
  )
  register_core_agent_tools()
  retrieve, run_program = AgentManager._bind_tools(("retrieve", "run_retrieval_program"))
  query = retrieve.input_model.model_validate(
    {"query": " example ", "features": ["lexical"]}
  )
  assert query.model_dump()["features"] == ("lexical",)
  assert query.model_dump()["query"] == "example"
  assert "class Query:" in run_program.definition.description
  request = run_program.input_model.model_validate({"script": "21 * 2"})
  response = run_program.handler(request)
  assert inspect.isawaitable(response)
  assert (await response)["value"] == 42


def test_one_search_page_can_be_read_in_one_agent_batch():
  register_core_agent_tools()
  retrieve, entities, resolver = AgentManager._bind_tools(
    ("retrieve", "get_entities", "resolver")
  )
  ids = range(1, 101)
  retrieve.input_model.model_validate(
    {"query": "example", "limit": 100, "features": ["lexical"]}
  )
  entities.input_model.model_validate(
    {"entities": [{"type": "block", "id": i} for i in ids]}
  )
  resolver.input_model.model_validate(
    {"action": "invoke", "calls": [{"block_id": i, "method": "get_label"} for i in ids]}
  )
