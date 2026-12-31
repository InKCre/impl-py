"""Unicode source remains readable without a browser or source Peer."""

import datetime
import inspect
from unittest.mock import AsyncMock

import pytest

from inkcre_core.business.info_base.resolver import (
  MarkdownResolver,
  ResolverManager,
  register_core_resolvers,
)
from inkcre_core.schemas.info_base.block import BlockModel


async def test_markdown_keeps_source_and_unicode(monkeypatch):
  register_core_resolvers()
  assert (
    ResolverManager.match_media_type("text/markdown; charset=utf-8") == "core.markdown.v1"
  )
  source = (
    "# 中文\n\n```html\n<node>& value\n  indented\n```\n[link](https://example.org)\n"
  )
  now = datetime.datetime.now(datetime.UTC)
  block = BlockModel(
    id=1,
    resolver="core.markdown.v1",
    storage=None,
    content=source,
    created_at=now,
    updated_at=now,
  )
  reader = ResolverManager.get(block)
  assert isinstance(reader, MarkdownResolver)
  assert await reader.get_text() == source
  monkeypatch.setattr(
    BlockModel, "get_hydrated_content", AsyncMock(return_value=source.encode("utf-16"))
  )
  assert await reader.get_text(refresh=True) == source


async def test_agent_can_discover_and_draft_markdown():
  from inkcre_core.business.agent import AgentManager, ToolExecutionError
  from inkcre_core.business.info_base.resolver.markdown import MarkdownDraftInput
  from inkcre_core.business.organization.tools import (
    DRAFT_GRAPH_TOOL,
    GET_DRAFT_GRAPH_SCHEMA_TOOL,
  )

  register_core_resolvers()
  resolver = "core.markdown.v1"
  source = "# 标题\n\n**text**\n"
  assert MarkdownResolver.create_graph(source).block.content == source
  assert ResolverManager.get_draft_capability(resolver).input_model is MarkdownDraftInput
  draft, discovery = AgentManager._bind_tools(
    (DRAFT_GRAPH_TOOL, GET_DRAFT_GRAPH_SCHEMA_TOOL)
  )
  discovery_input = discovery.input_model.model_validate({"resolver_types": [resolver]})
  schemas = discovery.handler(discovery_input)
  assert inspect.isawaitable(schemas)
  assert (await schemas)["resolvers"][0]["input_schema"]["required"] == ["text"]

  draft_input = draft.input_model.model_validate(
    {
      "resolver_type": resolver,
      "input": {"text": source},
      "local_block_id_start": -11,
    }
  )
  response = draft.handler(draft_input)
  assert inspect.isawaitable(response)
  result = await response
  assert result["blocks"][0]["id"] == -11
  assert result["blocks"][0]["resolver"] == resolver
  assert result["blocks"][0]["content"] == source
  assert result["blocks"][0]["storage"] is None
  assert result["relations"] == []
  bad = draft.input_model.model_validate(
    {"resolver_type": resolver, "input": {"wrong": source}}
  )
  response = draft.handler(bad)
  assert inspect.isawaitable(response)
  with pytest.raises(ToolExecutionError) as error:
    await response
  assert error.value.content == {
    "error": "invalid_resolver_input",
    "input_schema": MarkdownDraftInput.model_json_schema(),
  }
