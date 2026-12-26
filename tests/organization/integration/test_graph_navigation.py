"""Bounded graph reads against PostgreSQL, including the evidence returned to callers."""

import asyncio
from contextlib import contextmanager

import pytest
import sqlalchemy
from sqlalchemy import event

from inkcre_core.business.graph_retrieval import GraphNavigationRetrievalManager
from inkcre_core.business.organization import SupersessionBehaviorResolver
from inkcre_core.persistence.info_base.repository import RelationRepository
from inkcre_core.persistence.info_base.uow import graph_read_uow
from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.relation import RelationModel
from tests.database import TestSession, seed_blocks, seed_relation

pytestmark = pytest.mark.database


@contextmanager
def _blocks(count: int):
  with TestSession() as session:
    blocks = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=f"node {i}") for i in range(count)),
      session,
    )
    ids = [block.id for block in blocks if block.id is not None]
    session.commit()
  try:
    yield blocks[0], ids
  finally:
    with TestSession() as session:
      session.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id = ANY(:ids)"), {"ids": ids}
      )
      session.commit()


def test_incident_edges_preserve_frontier_order_and_rebind_filters(async_runner):
  with _blocks(3) as (_, (a, b, c)):
    with TestSession() as session:
      first = seed_relation(a, b, "cites", session)
      second = seed_relation(a, b, "supports", session)
      seed_relation(b, b, "supports", session)
      third = seed_relation(c, b, "cites", session)
      session.commit()

    async def read(
      nodes, direction: GraphDirection = "both", contents=None, disabled=(), limit=20
    ):
      async with graph_read_uow() as uow:
        rows = await uow.relations.read_incident_edges(
          nodes,
          direction=direction,
          contents=contents,
          disabled_contents=disabled,
          limit=limit,
        )
        return [(node, edge) for node, edge, *_ in rows]

    assert async_runner.run(read([c, b, a], limit=4)) == [
      (c, third.id),
      (b, first.id),
      (b, second.id),
      (b, third.id),
    ]
    assert async_runner.run(read([a, c, a], limit=4)) == [
      (a, first.id),
      (a, second.id),
      (c, third.id),
      (a, first.id),
    ]
    assert async_runner.run(read([b], "in", ("cites",), ("supports",))) == [
      (b, first.id),
      (b, third.id),
    ]
    assert async_runner.run(read([b], "in", ("cites", "supports"), ("cites",))) == [
      (b, second.id)
    ]
    assert async_runner.run(read([a, b], "out", disabled=("supports",))) == [(a, first.id)]
    assert async_runner.run(read([a, b], "out", ())) == []


def test_path_budget_counts_neighbors_even_behind_parallel_edges(async_runner):
  with _blocks(4) as (_, (start, end, left, right)):
    with TestSession() as session:
      older = seed_relation(start, end, "supports", session)
      newer = seed_relation(start, end, "edited", session)
      session.connection().execute(
        sqlalchemy.text(
          "INSERT INTO inkcre.relations (from_, to_, content) "
          "SELECT source, target, 'noise' FROM generate_series(1, 10000) "
          "CROSS JOIN (VALUES (:start, :left), (:right, :end)) AS e(source, target)"
        ),
        {"start": start, "end": end, "left": left, "right": right},
      )
      session.commit()

    find = GraphNavigationRetrievalManager.find_path
    for source, target, direction in (
      (start, end, "out"),
      (end, start, "in"),
      (start, end, "both"),
    ):
      path = async_runner.run(
        find(source, target, direction=direction, max_explored_blocks=3)
      )
      assert path.status == "found"
      assert path.block_path == (source, target)
      assert path.relation_path == (newer.id,)
      assert path.graph.relations[0].id == newer.id

    limited = async_runner.run(find(start, end, max_explored_blocks=2))
    assert limited.status == "limit_reached"
    filtered = async_runner.run(
      find(start, end, contents=("supports",), max_explored_blocks=2)
    )
    assert filtered.status == "found"
    assert filtered.relation_path == (older.id,)


def test_path_joins_the_two_searches_with_the_newest_same_depth_proof(async_runner):
  with _blocks(7) as (_, (start, left, right, middle, other, extra, end)):
    with TestSession() as session:
      seed_relation(start, left, "r", session)
      first = seed_relation(start, right, "r", session)
      seed_relation(left, middle, "r", session)
      second = seed_relation(right, middle, "r", session)
      last = seed_relation(middle, end, "r", session)
      seed_relation(other, end, "r", session)
      seed_relation(extra, end, "r", session)
      session.commit()

    find = GraphNavigationRetrievalManager.find_path
    path = async_runner.run(find(start, end, direction="out", max_hops=3))
    assert path.status == "found"
    assert path.block_path == (start, right, middle, end)
    assert path.relation_path == (first.id, second.id, last.id)
    limited = async_runner.run(find(start, end, direction="out", max_hops=2))
    assert limited.status == "limit_reached"


def test_wide_component_batches_both_directions_and_preserves_cycle_evidence(
  async_runner, application_core_scope
):
  with _blocks(203) as (focal, ids):
    root, *leaves, tail = ids
    with TestSession() as session:
      parallel = seed_relation(root, leaves[0], "supersedes", session)
      tree = [
        RelationModel(from_block_id=root, to_block_id=leaf, content="supersedes")
        if i % 2 == 0
        else RelationModel(from_block_id=leaf, to_block_id=root, content="supersedes")
        for i, leaf in enumerate(leaves)
      ]
      # The oldest incoming leaf is alone in the second batch. Only it reaches tail.
      tree.append(
        RelationModel(from_block_id=leaves[1], to_block_id=tail, content="supersedes")
      )
      session.add_all(tree)
      cycle = seed_relation(leaves[0], leaves[1], "supersedes", session)
      session.commit()

    statements = []

    def record(_conn, _cursor, statement, *_):
      statements.append(statement)

    engine = application_core_scope.engine.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
      result = async_runner.run(
        GraphNavigationRetrievalManager.get_connected_components(
          (root, leaves[-1], leaves[0], root), contents=("supersedes",)
        )
      )
      component_queries = len(statements)
      statements.clear()
      history = async_runner.run(SupersessionBehaviorResolver(focal).read_lineage(root))
      history_queries = len(statements)
    finally:
      event.remove(engine, "before_cursor_execute", record)

    assert not result.truncated
    (component,) = result.components
    assert component.seed_block_ids == (root, leaves[-1], leaves[0])
    assert set(component.member_block_ids) == set(ids)
    tree_ids = {r.id for r in tree}
    assert {r.id for r in result.proof_graph.relations} == tree_ids
    assert not history.truncated
    assert history.cycle_detected and history.current_block_ids == ()
    assert {r.id for r in history.graph.relations} == tree_ids | {cycle.id, parallel.id}
    # Two Block reads and four frontier batches (root, 200 leaves, last leaf, tail).
    assert max(component_queries, history_queries) <= 6


def test_component_budget_preserves_breadth_first_order_and_reserves_seeds(async_runner):
  with _blocks(6) as (_, (root, left, right, child, other, isolated)):
    with TestSession() as session:
      first = seed_relation(root, left, "supersedes", session)
      second = seed_relation(right, root, "supersedes", session)
      third = seed_relation(left, child, "supersedes", session)
      seed_relation(right, other, "supersedes", session)
      seed_relation(root, isolated, "irrelevant", session)
      session.commit()

    components = GraphNavigationRetrievalManager.get_connected_components
    seeds = (root, isolated, -1, right)
    result = async_runner.run(
      components(seeds, contents=("supersedes",), max_explored_relations=3)
    )
    assert result.truncated and result.missing_seed_block_ids == (-1,)
    main, singleton = result.components
    assert main.seed_block_ids == (root, right)
    assert set(main.member_block_ids) == {root, left, right, child}
    assert singleton.member_block_ids == (isolated,)
    assert [r.id for r in result.proof_graph.relations] == [first.id, second.id, third.id]

    limited = async_runner.run(
      components(seeds, contents=("supersedes",), max_explored_blocks=4)
    )
    assert limited.truncated
    assert {b.id for b in limited.proof_graph.blocks} == {root, left, right, isolated}
    assert [r.id for r in limited.proof_graph.relations] == [first.id, second.id]


def test_exact_incidence_budget_and_self_loop_in_lineage(async_runner):
  with _blocks(2) as (focal, (successor, predecessor)):
    history = SupersessionBehaviorResolver(focal).read_lineage
    edge = seed_relation(successor, predecessor, "supersedes")
    exact = async_runner.run(history(predecessor, max_explored_relations=2))
    assert not exact.truncated and exact.current_block_ids == (successor,)

    loop = seed_relation(successor, successor, "supersedes")
    partial = async_runner.run(history(successor, max_explored_relations=3))
    assert partial.truncated and partial.current_block_ids == ()
    assert partial.cycle_detected
    assert [r.id for r in partial.graph.relations] == [loop.id, edge.id]


def test_incomplete_relations_do_not_consume_graph_budgets(async_runner):
  with _blocks(2) as (focal, (start, end)):
    with TestSession() as session:
      edge = seed_relation(start, end, "supersedes", session)
      session.connection().execute(
        sqlalchemy.text(
          "INSERT INTO inkcre.relations (from_, to_, content) VALUES "
          "(:start, NULL, 'supersedes'), (NULL, :start, 'supersedes')"
        ),
        {"start": start},
      )
      session.commit()

    path = async_runner.run(
      GraphNavigationRetrievalManager.find_path(start, end, max_explored_blocks=2)
    )
    assert path.status == "found" and path.relation_path == (edge.id,)
    history = async_runner.run(
      SupersessionBehaviorResolver(focal).read_lineage(start, max_explored_blocks=2)
    )
    assert not history.truncated and history.current_block_ids == (start,)
    assert [r.id for r in history.graph.relations] == [edge.id]


def test_component_uses_one_snapshot_when_a_bridge_is_deleted(async_runner, monkeypatch):
  with _blocks(3) as (_, (start, bridge, end)):
    first = seed_relation(start, bridge, "r")
    second = seed_relation(bridge, end, "r")
    read = RelationRepository.get_component_edges

    def delete_bridge():
      with TestSession() as session:
        session.connection().execute(
          sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id = :id"), {"id": bridge}
        )
        session.commit()

    async def delete_after_first_read(self, *args, **kwargs):
      rows = await read(self, *args, **kwargs)
      monkeypatch.setattr(RelationRepository, "get_component_edges", read)
      await asyncio.to_thread(delete_bridge)
      return rows

    monkeypatch.setattr(RelationRepository, "get_component_edges", delete_after_first_read)
    components = GraphNavigationRetrievalManager.get_connected_components
    before = async_runner.run(components((start, end), contents=("r",)))
    assert {b.id for b in before.proof_graph.blocks} == {start, bridge, end}
    assert [r.id for r in before.proof_graph.relations] == [first.id, second.id]

    after = async_runner.run(components((start, end), contents=("r",)))
    assert [c.seed_block_ids for c in after.components] == [(start,), (end,)]
    assert not after.proof_graph.relations
