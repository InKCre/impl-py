from collections.abc import Callable
from contextlib import nullcontext
import inspect
from unittest.mock import AsyncMock, Mock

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


def test_eligibility_reuses_descriptions_but_rechecks_local_binding(
  monkeypatch, async_runner
):
  class Local(AgentManager):
    _TOOLS = {}

  class Input(pydantic.BaseModel):
    query: str

  schema = Mock(wraps=Input.model_json_schema)
  monkeypatch.setattr(Input, "model_json_schema", schema)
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
  eligible = AsyncMock(side_effect=[True, False])
  monkeypatch.setattr(AIManager, "can_execute", eligible)

  assert async_runner.run(Local.can_execute(1, "text"))
  assert not async_runner.run(Local.can_execute(1, "text"))
  assert factory.call_count == 2
  Local.get_tool("search").input_schema.clear()
  assert Local._bind_tools(agent.tools)[0].definition.input_schema
  schema.assert_called_once_with()
  monkeypatch.delattr(Input, "model_json_schema")

  factory.return_value = None
  with pytest.raises(AgentToolBindingError):
    async_runner.run(Local.can_execute(1, "text"))

  class Unrelated(pydantic.BaseModel):
    other: int

  factory.return_value = Unrelated
  with pytest.raises(AgentToolBindingError, match="search.*Input"):
    Local._bind_tools(agent.tools)

  class Broken(Input):
    callback: Callable[[], str]

  factory.return_value = Broken
  with pytest.raises(pydantic.PydanticInvalidForJsonSchema):
    async_runner.run(Local.can_execute(1, "text"))

  agent.tools = ("missing",)
  assert not async_runner.run(Local.can_execute(1, "text"))
  assert eligible.await_count == 2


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


def test_binding_keeps_the_thread_snapshot_but_checks_live_drafts(
  monkeypatch, application_core_scope, async_runner
):
  register_core_agent_tools()
  monkeypatch.setattr(
    ResolverManager, "RESOLVER_CLS", {TextResolver.__rsotype__: TextResolver}
  )

  class Plugin(TextResolver, rso_type="test.draft.v1"):
    pass

  keys = ("resolver", "draft_graph")
  resolver, draft = AgentManager._bind_tools(keys)
  resolver.definition.input_schema.clear()
  again, same = AgentManager._bind_tools(keys)
  assert again.input_model is resolver.input_model and again.definition.input_schema
  assert same.input_model is draft.input_model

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
    async_runner.run(result)


def test_draft_reloads_the_same_id_without_passing_the_old_plugins_model(
  monkeypatch, async_runner
):
  from inkcre_core.business.info_base.resolver.markdown import MarkdownResolver

  register_core_agent_tools()
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  class First(TextResolver, rso_type="test.reload.v1"):
    pass

  (draft,) = AgentManager._bind_tools(("draft_graph",))
  request = {"resolver_type": First.__rsotype__, "input": {"text": "sample"}}
  previous = draft.input_model.model_validate(request)
  assert previous.model_dump(exclude_unset=True) == request
  ResolverManager.RESOLVER_CLS.clear()

  class Replacement(MarkdownResolver, rso_type="test.reload.v1"):
    pass

  result = draft.handler(previous)
  assert inspect.isawaitable(result)
  assert async_runner.run(result)["blocks"][0]["content"] == "sample"

  class Changed(pydantic.BaseModel):
    title: str

  monkeypatch.setattr(Replacement, "draft_input_model", Changed)
  result = draft.handler(previous)
  assert inspect.isawaitable(result)
  with pytest.raises(ToolExecutionError) as failure:
    async_runner.run(result)
  assert failure.value.content == {"error": "resolver_input_changed"}


def test_draft_tools_only_admit_requested_resolvers(
  monkeypatch, application_core_scope, async_runner
):
  register_core_agent_tools()
  monkeypatch.setattr(
    ResolverManager, "RESOLVER_CLS", {TextResolver.__rsotype__: TextResolver}
  )

  class Selected(TextResolver, rso_type="test.selected.v1"):
    pass

  class Other(TextResolver, rso_type="test.other.v1"):
    pass

  schema, draft = AgentManager._bind_tools(("get_draft_graph_schema", "draft_graph"))
  admitted = []

  def admit(owner):
    admitted.append(owner)
    return nullcontext(True)

  monkeypatch.setattr(application_core_scope, "admit", admit)
  keys = [Selected.__rsotype__, TextResolver.__rsotype__, Selected.__rsotype__]
  result = schema.handler(schema.input_model.model_validate({"resolver_types": keys}))
  assert inspect.isawaitable(result)
  response = async_runner.run(result)
  assert [item["resolver_type"] for item in response["resolvers"]] == keys
  assert sorted(owner.__rsotype__ for owner in admitted) == sorted(set(keys))

  admitted.clear()
  request = {"resolver_type": TextResolver.__rsotype__, "input": {"text": "sample"}}
  result = draft.handler(draft.input_model.model_validate(request))
  assert inspect.isawaitable(result)
  async_runner.run(result)
  assert admitted == [TextResolver]


def test_resolver_binding_changes_only_for_distinct_call_signatures(monkeypatch):
  register_core_agent_tools()
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})

  def bind():
    return AgentManager._bind_tools(("resolver",))[0].input_model

  original = bind()
  key = "test.label.v1"

  class Same(TextResolver, rso_type=key):
    async def get_label(self, *, refresh: bool = False) -> str:
      return "same"

  assert bind() is original
  ResolverManager.RESOLVER_CLS.pop(key)

  class Detailed(TextResolver, rso_type=key):
    async def get_label(self, *, refresh: bool = False, detail: bool = False) -> str:
      return "detailed"

  expanded = bind()
  schema = expanded.model_json_schema(ref_template="#/components/schemas/{model}")
  definitions = schema["$defs"]
  advertised = schema["properties"]["calls"]["items"]
  assert (
    advertised == definitions["BoundResolverInvokeInput"]["properties"]["calls"]["items"]
  )
  for entry in advertised["anyOf"]:
    assert entry["$ref"].startswith("#/components/schemas/")
    assert entry["$ref"].split("/")[-1] in definitions
  assert len([name for name in definitions if name.startswith("get_label_Call_")]) == 2
  assert "detail" in definitions["Detailed_get_label_Arguments"]["properties"]

  ResolverManager.RESOLVER_CLS.pop(key)
  assert bind().model_json_schema() == original.model_json_schema()


def test_agent_binds_feature_query_and_read_only_retrieval_program(
  async_runner, monkeypatch
):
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
  assert async_runner.run(response)["value"] == 42
