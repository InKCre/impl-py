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
  async def missing_entities(blocks, relations):
    assert blocks == {1} and not relations
    return {}, {}

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.get_entity_records", missing_entities
  )
  register_core_agent_tools()
  retrieve, run_program = AgentManager._bind_tools(("retrieve", "run_retrieval_program"))
  query = retrieve.input_model.model_validate(
    {"query": " example ", "features": ["lexical"]}
  )
  assert query.model_dump()["features"] == ("lexical",)
  assert query.model_dump()["query"] == "example"
  request = run_program.input_model.model_validate(
    {
      "program": {
        "version": 1,
        "steps": [{"id": "s", "op": "seed", "entities": ["block:1"]}],
        "output": "s",
      }
    }
  )
  response = run_program.handler(request)
  assert inspect.isawaitable(response)
  assert async_runner.run(response) == {
    "status": "not_found",
    "deterministic": True,
    "items": [],
    "steps": [{"id": "s", "op": "seed", "status": "not_found", "count": 0}],
  }
