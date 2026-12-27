from collections.abc import Callable
from contextlib import nullcontext
import inspect
from unittest.mock import AsyncMock, Mock

import jsonschema  # pyrefly: ignore[untyped-import]
import pydantic
import pytest

from inkcre_core.business.agent import (
  AgentManager,
  AgentToolBindingError,
  ToolExecutionError,
  register_core_agent_tools,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  TextResolver,
  UnknownDraftResolverError,
)
from inkcre_core.schemas.agent import AgentDefinitionModel


async def test_eligibility_follows_current_model_and_tool_availability(monkeypatch):
  class Local(AgentManager):
    _TOOLS = {}

  class Input(pydantic.BaseModel):
    query: str

  class Broken(Input):
    callback: Callable[[], str]

  factory = Mock(return_value=Input)

  @Local.tool(
    "search", description="Search", input_model_factory=factory, cache_by_input_model=True
  )
  def search(input: Input) -> str:
    return input.query

  agent = AgentDefinitionModel(
    name="probe", system_prompt="", tools=("search",), model=1, max_model_calls_per_turn=1
  )
  monkeypatch.setattr(Local, "get_definition", AsyncMock(return_value=agent))
  monkeypatch.setattr(AIManager, "can_execute", AsyncMock(return_value=True))

  assert await Local.can_execute(1, "text")
  factory.return_value = Broken
  with pytest.raises(pydantic.PydanticInvalidForJsonSchema):
    await Local.can_execute(1, "text")
  factory.return_value = pydantic.BaseModel
  with pytest.raises(AgentToolBindingError):
    await Local.can_execute(1, "text")
  agent.tools = ("missing",)
  assert not await Local.can_execute(1, "text")


def test_dynamic_schema_can_change_without_a_new_model():
  class Local(AgentManager):
    _TOOLS = {}

  title = "Before"

  def describe(schema: dict[str, pydantic.JsonValue]) -> None:
    schema["title"] = title

  class Input(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(json_schema_extra=describe)

  @Local.tool("live", description="Live", input_model_factory=lambda: Input)
  def live(input: Input) -> None:
    pass

  assert Local.get_tool("live").input_schema["title"] == "Before"
  title = "After"
  assert Local.get_tool("live").input_schema["title"] == "After"


async def test_binding_keeps_the_thread_snapshot_but_checks_live_drafts(
  monkeypatch, application_core_scope
):
  register_core_agent_tools()
  monkeypatch.setattr(
    ResolverManager, "RESOLVER_CLS", {TextResolver.__rsotype__: TextResolver}
  )

  from inkcre_core.business.info_base.resolver import Resolver
  from inkcre_core.business.info_base.resolver.text import TextDraftInput

  class ReadOnly(Resolver[str, str], rso_type="test.read.v1"):
    draft_description = "Legacy"
    draft_input_model = TextDraftInput

  label_request = {
    "action": "invoke",
    "calls": [{"block_id": 1, "method": "get_label", "arguments": {"detail": True}}],
  }

  def label_schema():
    return jsonschema.Draft202012Validator(AgentManager.get_tool("resolver").input_schema)

  original = label_schema()

  class Plugin(ReadOnly, rso_type="test.draft.v1"):
    create_graph = TextResolver.create_graph

    async def get_label(self, *, refresh: bool = False, detail: bool = False) -> str:
      return "detailed"

  assert not original.is_valid(label_request)
  label_schema().validate(label_request)

  (schema,) = AgentManager._bind_tools(("get_draft_graph_schema",))
  types = [Plugin.__rsotype__, TextResolver.__rsotype__, Plugin.__rsotype__]
  result = schema.handler(schema.input_model.model_validate({"resolver_types": types}))
  assert inspect.isawaitable(result)
  assert [r["resolver_type"] for r in (await result)["resolvers"]] == types

  keys = ("resolver", "draft_graph")
  resolver, draft = AgentManager._bind_tools(keys)
  with pytest.raises(pydantic.ValidationError):
    draft.input_model.model_validate(
      {"resolver_type": ReadOnly.__rsotype__, "input": {"text": "sample"}}
    )
  resolver.definition.input_schema.clear()
  assert AgentManager.get_tool("resolver").input_schema

  monkeypatch.setattr(
    application_core_scope, "admit", lambda owner: nullcontext(owner is not Plugin)
  )
  _, current = AgentManager._bind_tools(keys)
  request = {"resolver_type": Plugin.__rsotype__, "input": {"text": "sample"}}
  with pytest.raises(pydantic.ValidationError):
    current.input_model.model_validate(request)
  previous = draft.input_model.model_validate(request)

  result = draft.handler(previous)
  assert inspect.isawaitable(result)
  with pytest.raises(UnknownDraftResolverError):
    await result
  del ResolverManager.RESOLVER_CLS[Plugin.__rsotype__]
  assert not label_schema().is_valid(label_request)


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
  assert failure.value.content == {"error": "resolver_input_changed"}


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
