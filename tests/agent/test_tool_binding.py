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
