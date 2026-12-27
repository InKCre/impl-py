"""Real PostgreSQL context and draft-to-submit graph proof."""

import json

import pytest

from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.organization import (
  DRAFT_GRAPH_TOOL,
  RefinementBehaviorResolver,
  SUBMIT_GRAPH_TOOL,
  RuminationBehaviorResolver,
)
from inkcre_core.schemas.ai import (
  AssistantMessage,
  TextContentPart,
  ToolCall,
  ToolResultMessage,
  UserMessage,
)
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.main import SubmitGraphResult
from tests.database import (
  TestSession,
  read_block,
  read_relations,
  seed_block,
  seed_relation,
)

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


async def test_neighborhood_limits_and_self_loops():
  from inkcre_core.business.organization._shared import Neighborhood

  register_core_resolvers()
  focal = seed_block(BlockForm(resolver="core.text.v1", content="seed"))
  other = seed_block(BlockForm(resolver="core.text.v1", content="neighbor"))
  outgoing = seed_block(BlockForm(resolver="core.text.v1", content="value"))
  assert focal.id and other.id and outgoing.id
  with TestSession.begin() as db:
    reply = seed_relation(other.id, focal.id, "reply", db)
    for i in range(24):
      seed_relation(focal.id, outgoing.id, str(i), db)
    seed_relation(focal.id, focal.id, "loop", db)

  message = await RefinementBehaviorResolver._build_initial_message(focal.id)
  assert message is not None
  assert isinstance(message.content[0], TextContentPart)
  rows = json.loads(message.content[0].text)["direct_relations"]
  assert [r["content"] for r in rows] == [str(i) for i in range(5, 24)] + ["loop"]
  assert rows[-1]["direction"] == "outgoing"

  media = await Neighborhood.load(focal, "media")
  rows = await media.describe()
  assert len(rows) == 21
  assert rows[0]["property"] == "loop"
  assert rows[-1]["property"] == "reply" and rows[-1]["direction"] == "incoming"
  assert all(set(r) == {"direction", "property", "other_block"} for r in rows)
  assert rows[-1]["other_block"] == {
    "id": other.id,
    "label": "text <neighbor>",
  }

  message = await RuminationBehaviorResolver._build_initial_message(focal.id)
  assert message is not None
  assert isinstance(message.content[0], TextContentPart)
  context = json.loads(message.content[0].text)
  assert context["focal_block"] == {
    "id": focal.id,
    "resolver": "core.text.v1",
    "text": "seed",
  }
  incoming, *sent, loop = context["direct_relations"]
  assert incoming == {
    "id": reply.id,
    "direction": "incoming",
    "property": "reply",
    "other_block": {"id": other.id, "resolver": "core.text.v1", "label": "text <neighbor>"},
  }
  assert loop["direction"] == "self"
  assert [row["property"] for row in sent] == list(map(str, range(24)))
  assert all(
    row["direction"] == "outgoing" and row["other_block"]["id"] == outgoing.id
    for row in sent
  )


async def test_rumination_drafts_submits_and_retains_both_interpretations(
  monkeypatch, configured_rumination
):
  register_core_resolvers()
  focal = seed_block(BlockForm(resolver="core.text.v1", content="Coarse source document"))
  assert focal.id is not None
  insights = iter(["First insight", "Another insight"])
  submitted = []

  async def chat(_cls, model, messages, tools, tool_choice):
    assert model == configured_rumination
    assert {tool.id for tool in tools} == {DRAFT_GRAPH_TOOL, SUBMIT_GRAPH_TOOL}
    assert tool_choice == "auto"
    last = messages[-1]
    if isinstance(last, UserMessage):
      assert isinstance(last.content[0], TextContentPart)
      assert json.loads(last.content[0].text)["focal_block"]["id"] == focal.id
      call = ToolCall(
        id="draft",
        tool=DRAFT_GRAPH_TOOL,
        arguments={
          "resolver_type": "core.text.v1",
          "input": {"text": next(insights)},
          "local_block_id_start": -11,
        },
      )
    else:
      assert isinstance(last, ToolResultMessage)
      (result,) = last.results
      assert not result.is_error
      if result.tool_call_id == "submit":
        (mapping,) = SubmitGraphResult.model_validate(result.content).blocks
        assert mapping.local_id == -11
        submitted.append(mapping.id)
        return AssistantMessage(content="complete")
      assert result.tool_call_id == "draft" and isinstance(result.content, dict)
      relation = {
        "content": "interpretation",
        "from_block_id": focal.id,
        "to_block_id": -11,
      }
      call = ToolCall(
        id="submit",
        tool=SUBMIT_GRAPH_TOOL,
        arguments={"graph": {**result.content, "relations": [relation]}},
      )
    return AssistantMessage(tool_calls=(call,))

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
  await RuminationBehaviorResolver.ruminate(focal.id)
  await RuminationBehaviorResolver.ruminate(focal.id)

  first, second = (read_block(identity) for identity in submitted)
  assert first and first.content == "First insight"
  assert second and second.content == "Another insight"
  relations = read_relations(focal.id, include_in=False, content="interpretation")
  assert sorted(rel.to_block_id for rel in relations) == sorted(submitted)
