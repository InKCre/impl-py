from contextlib import nullcontext
import inspect

import pydantic
import pytest

from inkcre_core.business.agent import AgentManager, register_core_agent_tools
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  TextResolver,
  UnknownDraftResolverError,
)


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
