import asyncio

import pytest

from inkcre_core.business.ai import AIManager
from inkcre_core.business.retrieval_program import (
  InvalidRetrievalProgram,
  run_retrieval_program,
)
from inkcre_core.business.retrieval_program import graph
from inkcre_core.business.retrieval_program.ranking import fuse
from inkcre_core.schemas.ai import AssistantMessage, ToolCall
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.retrieval_program import PropagateStep, RetrievalItem, SeedReason


def test_rrf_uses_input_rank_and_deduplicates_reasons():
  first = RetrievalItem(entity="relation:2", score=100, reasons=[SeedReason(rank=1)])
  second = RetrievalItem(entity="block:10", score=1, reasons=[SeedReason(rank=2)])
  result = fuse(((first, second), (second, first)), 60, (1, 1))
  assert [item.entity for item in result] == [second.entity, first.entity]
  assert result[0].score == 1 / 61 + 1 / 62
  assert result[0].reasons == second.reasons
  assert result[1].reasons == first.reasons
  assert first.score == 100


def test_path_tie_can_appear_after_attenuation():
  paths = []
  graph.record_path(paths, graph.Path((1, 2), (1,), 0.2))
  graph.record_path(paths, graph.Path((1, 2), (2,), 0.3))
  edge = graph.Edge(3, 3, "links", "out")
  evidence = [path.through(edge, lambda value: value * 1e-16) for path in paths]
  assert graph.best_path(evidence).relations == (1, 3)
  assert graph.best_path([*evidence, graph.Path((2, 3), (4,), 1e-17)]).relations == (4,)


@pytest.mark.parametrize(
  "step",
  [
    {"op": "seed", "entities": ["block:9999999999999999999999"]},
    {"op": "propagate", "from": "first", "similarity": True},
    {"op": "propagate", "from": "first", "decision": "model"},
    {"op": "propagate", "from": "first", "decay": True},
    {"op": "feature", "query": "q", "features": ["lexical", "lexical"]},
    {"op": "fuse", "inputs": ["first"], "weights": [1, 2]},
  ],
)
def test_entire_program_is_checked_before_reading(step, monkeypatch):
  from inkcre_core.business import retrieval_program

  async def unexpected_read(*args, **kwargs):
    pytest.fail("Validation must precede reads")

  monkeypatch.setattr(retrieval_program, "get_entity_records", unexpected_read)
  program = {
    "version": 1,
    "steps": [
      {"id": "first", "op": "seed", "entities": ["block:1"]},
      {"id": "last", **step},
    ],
    "output": "last",
  }
  with pytest.raises(InvalidRetrievalProgram, match="validation error"):
    asyncio.run(run_retrieval_program(program))


@pytest.mark.parametrize(
  "output",
  [
    None,
    {"weights": [{"relation": "relation:20", "weight": True}], "stop": False},
    {"weights": [{"relation": "relation:999", "weight": 0}], "stop": True},
    {"weights": [{"relation": "relation:20", "weight": 0}] * 2, "stop": False},
    {"weights": [], "stop": "false"},
    {"weights": [{"relation": "relation:20", "weight": 0.2}], "stop": False},
  ],
)
def test_invalid_decision_falls_back(output, monkeypatch):
  calls = _configure_model(monkeypatch, output)
  result = asyncio.run(graph.propagate(_model_step(), {1: 1}))
  assert calls == ["block:1", "block:2"]
  assert result.decision == "rules_fallback"
  assert result.deterministic
  assert result.model_calls == 2
  assert [item.score for item in result.items] == [0.5, 0.25]


def test_model_budget_falls_back_only_after_actual_call(monkeypatch):
  calls = _configure_model(
    monkeypatch, {"weights": [{"relation": "relation:20", "weight": 0.5}], "stop": False}
  )
  result = asyncio.run(graph.propagate(_model_step(max_model_calls=1), {1: 1}))
  assert calls == ["block:1"]
  assert result.model_calls == 1
  assert not result.deterministic
  assert result.decision == "rules_fallback"
  assert [item.score for item in result.items] == [0.25, 0.125]


def test_model_stop_and_determinism(monkeypatch):
  calls = _configure_model(monkeypatch, {"weights": [], "stop": True})
  result = asyncio.run(graph.propagate(_model_step(), {1: 1}))
  assert calls == ["block:1"]
  assert result.status == "not_found"
  assert result.decision == "model"
  assert not result.deterministic


def test_rule_weights_disable_nonpositive_edges(monkeypatch):
  async def edges(nodes, step):
    return {1: [graph.Edge(1, 2, "blocked", "out"), graph.Edge(2, 3, "allowed", "out")]}

  monkeypatch.setattr(graph, "_edges", edges)
  step = PropagateStep.model_validate(
    {
      "id": "p",
      "op": "propagate",
      "from": "s",
      "depth": 1,
      "relation_weights": {"blocked": -1},
    }
  )
  (item,) = asyncio.run(graph.propagate(step, {1: 1})).items
  assert item.entity == "block:3"
  assert item.score == 0.5


def test_model_requested_without_eligible_edges_is_deterministic(monkeypatch):
  calls = _configure_model(monkeypatch, {"weights": [], "stop": False})

  async def no_edges(nodes, step):
    return {}

  monkeypatch.setattr(graph, "_edges", no_edges)
  result = asyncio.run(graph.propagate(_model_step(), {1: 1}))
  assert result.decision == "model"
  assert result.deterministic is True
  assert result.model_calls == 0
  assert calls == []


def _model_step(**options):
  return PropagateStep.model_validate(
    {
      "id": "p",
      "op": "propagate",
      "from": "s",
      "decision": "model",
      "query": "q",
      **options,
    }
  )


def _configure_model(monkeypatch, output):
  import json

  calls: list[str] = []

  async def config():
    return 9

  async def edges(nodes, step):
    return {node: [graph.Edge(19 + node, node + 1, "links", "out")] for node in nodes}

  async def records(nodes, relations):
    return {
      node: BlockModel(id=node, resolver="core.text.v1", content=f"node {node}")
      for node in nodes
    }, {}

  async def label(block):
    return block.content

  async def chat(model, messages, tools, tool_choice):
    assert model == 9
    request = json.loads(messages[1].content[0].text)
    calls.append(request["node"]["entity"])
    assert request["query"] == "q"
    assert request["candidates"][0]["neighbor"]["label"].startswith("node ")
    if output is None:
      raise RuntimeError("Provider unavailable")
    return AssistantMessage(
      tool_calls=(ToolCall(id="decision", tool=tool_choice.tool, arguments=output),)
    )

  monkeypatch.setattr(graph, "configured_decision_model", config)
  monkeypatch.setattr(graph, "_edges", edges)
  monkeypatch.setattr(graph, "get_entity_records", records)
  monkeypatch.setattr(graph, "read_label", label)
  monkeypatch.setattr(AIManager, "chat", chat)
  return calls
