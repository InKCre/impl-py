import pytest
from sqlalchemy.exc import ProgrammingError

from inkcre_core.schemas.graph_retrieval import PropagationOptions
from inkcre_core.business.graph_retrieval import propagation as graph
from inkcre_core.business import feature_retrieval as feature
from inkcre_core.business.retrieval import fuse
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.retrieval import (
  FeatureReason,
  PropagationReason,
  StructureReason,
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
async def test_feature_projection_errors_use_public_codes_and_messages(
  feature_name, sqlstate, code, monkeypatch
):
  class DatabaseError(RuntimeError):
    @property
    def sqlstate(self):
      return sqlstate

  cause = DatabaseError("internal projection detail")

  async def lookup(request, blocks):
    assert request.query == "needle"
    raise ProgrammingError("secret SELECT", {}, cause)

  monkeypatch.setattr(feature, f"_{feature_name}", lookup)
  result = await feature.retrieve_features(
    FeatureQuery(query=" needle ", features=(feature_name,))
  )
  assert result.status == "failed" and not result.empty_lexical
  assert result.errors is not None
  (error,) = result.errors
  assert error.feature == feature_name
  assert error.code == code
  assert error.message == (
    "Feature retrieval unavailable" if code == "unavailable" else "Feature retrieval failed"
  )


def test_fuse_preserves_feature_evidence_and_ranks_graph_reasons():
  features = [FeatureReason(feature="lexical", rank=rank) for rank in range(1, 13)]
  structural = [
    StructureReason(source="block:1", relation=f"relation:{i}", direction="out")
    for i in range(10, 18)
  ]
  propagation = [
    PropagationReason(
      seed="block:1",
      blocks=("block:1", "block:2"),
      relations=("relation:10",),
      contribution=score,
    )
    for score in (0.25 / 12, 1 / 12)
  ]
  left = RetrievalItem(
    entity="block:2", score=1, reasons=[SeedReason(rank=1), *features[:6], *structural]
  )
  right = RetrievalItem(
    entity="block:2", score=1, reasons=[*features[6:], *propagation, structural[0]]
  )
  (item,) = fuse(([left], [right]), 60, [1, 1])
  assert item.reasons == [
    SeedReason(rank=1),
    *features,
    *reversed(propagation),
    *structural,
  ]


@pytest.mark.parametrize(
  "depth,seeds,expected",
  [
    (1, {1: 1.0}, "found"),
    (2, {1: 1.0}, "limit_reached"),
    (1, {1: 1.0, 2: 0.5}, "limit_reached"),
  ],
)
async def test_graph_budget_reached_only_when_work_remains(
  depth, seeds, expected, monkeypatch
):
  async def edges(nodes, step, limit, disabled_contents):
    return [(node, [graph.Edge(20, 3, "links", "out")]) for node in nodes], False

  monkeypatch.setattr(graph, "_edges", edges)
  result = await graph.propagate(PropagationOptions(depth=depth, max_expansions=1), seeds)
  assert result.status == expected
  assert result.budget == ("graph_expansions" if expected == "limit_reached" else None)
