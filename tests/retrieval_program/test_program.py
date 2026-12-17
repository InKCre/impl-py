import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import ProgrammingError

from inkcre_core.business.ai import AIManager
from inkcre_core.business import retrieval_program
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.retrieval_program import (
  InvalidRetrievalProgram,
  run_retrieval_program,
)
from inkcre_core.business.graph_retrieval import propagation as graph, semantic
from inkcre_core.business import feature_retrieval as feature
from inkcre_core.business.retrieval import fuse
from inkcre_core.schemas.ai import AssistantMessage, ToolCall
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.retrieval import (
  RetrievalItem,
  SeedReason,
)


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
    {"op": "seed", "entities": ["block:0"]},
    {"op": "seed", "entities": ["relation:-2"]},
    {"op": "seed", "entities": ["block:02"]},
    {"op": "seed", "entities": []},
    {"op": "seed", "entities": ["block:1"] * 101},
    {"op": "propagate", "from": "first", "similarity": True},
    {"op": "propagate", "from": "first", "decision": "model"},
    {"op": "propagate", "from": "first", "decay": True},
    {"op": "propagate", "from": "first", "query": None},
    {"op": "propagate", "from": "first", "profile": 0},
    {"op": "expand", "from": "first", "relation_contents": None},
    {"op": "feature", "query": "q", "features": ["lexical", "lexical"]},
    {"op": "filter", "from": "first", "storage": 0},
    {"op": "filter", "from": "first", "resolver": " "},
    {"op": "filter", "from": "first", "entity_type": None},
    {"op": "fuse", "inputs": ["first"], "weights": [1, 2]},
    {"op": "fuse", "inputs": ["first"], "k": 1001},
    {"op": "fuse", "inputs": ["first", "first"], "k": 0, "weights": [1e308, 1e308]},
  ],
)
def test_entire_program_is_checked_before_reading(step, monkeypatch):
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


@pytest.mark.parametrize("feature_name", ["lexical", "semantic"])
@pytest.mark.parametrize(
  "sqlstate, code",
  [
    ("42P01", "unavailable"),
    ("42703", "unavailable"),
    ("42501", "failed"),
    ("XX000", "failed"),
  ],
)
def test_feature_projection_errors_use_public_codes_and_messages(
  feature_name, sqlstate, code, monkeypatch
):
  class DatabaseError(RuntimeError):
    @property
    def sqlstate(self):
      return sqlstate

  cause = DatabaseError("internal projection detail")

  async def lookup(request):
    assert request.query == "needle"
    raise ProgrammingError("secret SELECT", {}, cause)

  monkeypatch.setattr(feature, f"_{feature_name}", lookup)
  result = asyncio.run(
    feature.retrieve_features(FeatureQuery(query=" needle ", features=(feature_name,)))
  )
  assert result.status == "failed" and not result.empty_lexical
  assert result.errors is not None
  (error,) = result.errors
  assert error.feature == feature_name
  assert error.code == code
  assert error.message == (
    "Feature retrieval unavailable" if code == "unavailable" else "Feature retrieval failed"
  )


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
  result = asyncio.run(_run_model_program())
  assert calls == ["block:1", "block:2"]
  assert result.steps[-1].decision == "rules_fallback"
  assert result.deterministic
  assert [item.score for item in result.items] == [0.5, 0.25]


def test_model_runs_for_every_expanded_node(monkeypatch):
  calls = _configure_model(monkeypatch, {"weights": [], "stop": False})
  result = asyncio.run(_run_model_program())
  assert calls == ["block:1", "block:2"]
  assert not result.deterministic
  assert result.steps[-1].decision == "model"
  assert [item.score for item in result.items] == [0.5, 0.25]


@pytest.mark.parametrize("failure", ["read", "missing", "label", "dispatch"])
def test_model_failure_uses_rules_and_continues_to_next_node(monkeypatch, failure):
  calls = _configure_model(
    monkeypatch,
    {"weights": [{"relation": "relation:21", "weight": 0.5}], "stop": False},
  )
  read_records = semantic.get_entity_records
  get_resolver = semantic.ResolverManager.get
  chat = AIManager.chat

  async def records(nodes, relations):
    if 1 in nodes and failure == "read":
      raise RuntimeError("candidate read failed")
    blocks, edges = await read_records(nodes, relations)
    if 1 in nodes and failure == "missing":
      del blocks[2]
    return blocks, edges

  def resolver(block):
    if block.id == 1 and failure == "label":

      async def label():
        raise RuntimeError("candidate label failed")

      return SimpleNamespace(get_label=label)
    return get_resolver(block)

  async def dispatch(model, messages, **kwargs):
    if failure == "dispatch" and '"block:1"' in messages[1].content[0].text:
      raise RuntimeError("model target could not be loaded before dispatch")
    return await chat(model, messages, **kwargs)

  monkeypatch.setattr(semantic, "get_entity_records", records)
  monkeypatch.setattr(semantic.ResolverManager, "get", resolver)
  monkeypatch.setattr(AIManager, "chat", dispatch)
  result = asyncio.run(_run_model_program())
  assert calls == ["block:2"]
  assert result.steps[-1].decision == "rules_fallback"
  assert result.deterministic is False
  assert [(item.entity, item.score) for item in result.items] == [
    ("block:2", 0.5),
    ("block:3", 0.125),
  ]


def test_model_stop_and_determinism(monkeypatch):
  calls = _configure_model(monkeypatch, {"weights": [], "stop": True})
  result = asyncio.run(_run_model_program())
  assert calls == ["block:1"]
  assert result.status == "not_found"
  assert result.steps[-1].decision == "model"
  assert not result.deterministic


def test_successful_model_does_not_remove_unlisted_edges_from_denominator(monkeypatch):
  requests = []
  calls = _configure_model(
    monkeypatch,
    {"weights": [{"relation": "relation:20", "weight": 0.5}], "stop": False},
    requests=requests,
  )

  async def fanout(nodes, step, limit, disabled_contents):
    return [
      (nodes[0], [graph.Edge(20 + i, 2 + i, "links", "out") for i in range(17)])
    ], False

  monkeypatch.setattr(graph, "_edges", fanout)
  result = asyncio.run(
    run_retrieval_program(
      {
        "version": 1,
        "steps": [
          {"id": "s", "op": "seed", "entities": ["block:1"]},
          {
            "id": "p",
            "op": "propagate",
            "from": "s",
            "depth": 1,
            "decision": "model",
            "query": " q ",
          },
        ],
        "output": "p",
      }
    )
  )
  assert calls == ["block:1"]
  assert [row["relation"] for row in requests[0]["candidates"]] == [
    f"relation:{identity}" for identity in range(20, 36)
  ]
  seed, propagation = result.steps
  assert seed.deterministic is None
  assert propagation.decision == "model"
  assert propagation.deterministic is False
  assert result.deterministic is False
  assert len(result.items) == 17
  scores = {item.entity: item.score for item in result.items}
  assert scores["block:2"] == 0.25 / 17
  assert scores["block:18"] == 0.5 / 17


def test_model_requested_without_eligible_edges_is_deterministic(monkeypatch):
  calls = _configure_model(monkeypatch, {"weights": [], "stop": False})

  async def no_edges(nodes, step, limit, disabled_contents):
    return [(node, []) for node in nodes], False

  monkeypatch.setattr(graph, "_edges", no_edges)
  result = asyncio.run(_run_model_program())
  assert result.steps[-1].decision == "model"
  assert result.deterministic is True
  assert calls == []


@pytest.mark.parametrize("config_fails", [True, False])
@pytest.mark.parametrize("has_edges", [True, False])
def test_unavailable_model_uses_rules_even_at_zero_calls(
  config_fails, has_edges, monkeypatch
):
  async def config(key):
    if config_fails:
      raise RuntimeError("Configuration store unavailable")
    return None

  async def edges(nodes, step, limit, disabled_contents):
    incident = [graph.Edge(20, 2, "links", "out")] if has_edges else []
    return [(nodes[0], incident)], False

  async def seed_records(nodes, relations):
    return {1: object()}, {}

  monkeypatch.setattr(retrieval_program, "get_entity_records", seed_records)
  monkeypatch.setattr(DeploymentConfigService, "get", config)
  monkeypatch.setattr(graph, "_edges", edges)
  result = asyncio.run(_run_model_program(depth=1))
  assert result.steps[-1].decision == "rules_fallback"
  assert result.deterministic is True
  assert [item.score for item in result.items] == ([0.5] if has_edges else [])


async def _run_model_program(**options):
  return await run_retrieval_program(
    {
      "version": 1,
      "steps": [
        {"id": "s", "op": "seed", "entities": ["block:1"]},
        {
          "id": "p",
          "op": "propagate",
          "from": "s",
          "decision": "model",
          "query": "q",
          **options,
        },
      ],
      "output": "p",
    }
  )


def _configure_model(monkeypatch, output, *, requests=None):
  import json

  calls: list[str] = []

  async def config():
    return 9

  async def edges(nodes, step, limit, disabled_contents):
    return [
      (node, [graph.Edge(19 + node, node + 1, "links", "out")]) for node in nodes
    ], False

  async def records(nodes, relations):
    return {
      node: BlockModel(id=node, resolver="core.text.v1", content=f"node {node}")
      for node in nodes
    }, {}

  def resolver(block):
    async def label():
      return block.content

    return SimpleNamespace(get_label=label)

  async def chat(model, messages, tools, tool_choice):
    assert model == 9
    request = json.loads(messages[1].content[0].text)
    if requests is not None:
      requests.append(request)
    calls.append(request["node"]["entity"])
    assert request["query"] == "q"
    assert request["candidates"][0]["neighbor"]["label"].startswith("node ")
    if output is None:
      raise RuntimeError("Provider unavailable")
    return AssistantMessage(
      tool_calls=(ToolCall(id="decision", tool=tool_choice.tool, arguments=output),)
    )

  monkeypatch.setattr(semantic, "configured_decision_model", config)
  monkeypatch.setattr(graph, "_edges", edges)
  monkeypatch.setattr(semantic, "get_entity_records", records)
  monkeypatch.setattr(retrieval_program, "get_entity_records", records)
  monkeypatch.setattr(semantic.ResolverManager, "get", resolver)
  monkeypatch.setattr(AIManager, "chat", chat)
  return calls


def test_fuse_preserves_feature_evidence_and_ranks_graph_reasons(monkeypatch):
  from inkcre_core.schemas.retrieval import FeatureReason, LexicalReasonEvidence

  async def lexical(request):
    offset = 10 if request.query == "first" else 20
    return [
      RetrievalItem(
        entity="block:2",
        score=0,
        reasons=[
          FeatureReason(
            feature="lexical",
            rank=1,
            evidence=LexicalReasonEvidence(kind="text", entity=f"block:{offset + i}"),
          )
          for i in range(6)
        ],
      )
    ]

  async def records(nodes, relations):
    return {node: object() for node in nodes}, {}

  async def fanout(nodes, options, limit, disabled_contents=()):
    return [
      (node, [graph.Edge(edge, 2, "links", "out") for edge in range(10, 22)])
      for node in nodes
    ], False

  monkeypatch.setattr(feature, "_lexical", lexical)
  monkeypatch.setattr(retrieval_program, "get_entity_records", records)
  monkeypatch.setattr(graph, "_edges", fanout)
  steps = [
    {"id": "s", "op": "seed", "entities": ["block:1"]},
    {"id": "t", "op": "seed", "entities": ["block:2"]},
    {"id": "first", "op": "feature", "features": ["lexical"], "query": "first"},
    {"id": "second", "op": "feature", "features": ["lexical"], "query": "second"},
    {"id": "x", "op": "expand", "from": "s"},
    {"id": "weak", "op": "propagate", "from": "s", "depth": 1, "decay": 0.25},
    {"id": "strong", "op": "propagate", "from": "s", "depth": 1, "decay": 1},
    {"id": "out", "op": "fuse", "inputs": ["first", "x", "weak", "second", "strong", "t"]},
  ]
  result = asyncio.run(
    run_retrieval_program({"version": 1, "steps": steps, "output": "out"})
  )
  (item,) = result.items
  assert item.entity == "block:2"
  assert [reason.kind for reason in item.reasons] == [
    "seed",
    *["feature"] * 12,
    *["propagation"] * 2,
    *["structure"] * 6,
  ]
  evidence_entities = []
  for reason in item.reasons:
    if reason.kind == "feature":
      assert reason.evidence is not None
      evidence_entities.append(reason.evidence.entity)
  assert evidence_entities == [f"block:{i}" for i in (*range(10, 16), *range(20, 26))]
  assert [
    reason.contribution for reason in item.reasons if reason.kind == "propagation"
  ] == [1 / 12, 0.25 / 12]
  assert [reason.relation for reason in item.reasons if reason.kind == "structure"] == [
    f"relation:{i}" for i in range(10, 16)
  ]
