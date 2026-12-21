"""Real PostgreSQL journey across exact Organization graph effects."""

import uuid
from contextlib import contextmanager

import pytest
import sqlalchemy
from sqlalchemy import event
from sqlalchemy.exc import MultipleResultsFound

from inkcre_core.business.graph_navigation_retrieval import GraphNavigationRetrievalManager
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.business.organization import (
  DuplicateAssertionBehaviorResolver,
  EvidenceStanceBehaviorResolver,
  ExistingReferentAnchoringBehaviorResolver,
  HAS_MENTION_RELATION,
  OrganizationBlockNotFoundError,
  REFINES_RELATION,
  REFERS_TO_RELATION,
  RefinementBehaviorResolver,
  SUPERSEDES_RELATION,
  SupersessionBehaviorResolver,
  SYNTHESIS_RELATION,
  SynthesisBehaviorResolver,
  register_core_organization_behaviors,
)
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from tests.database import TestSession, seed_block, seed_blocks, seed_relation


pytestmark = pytest.mark.database


@contextmanager
def _without_block_loads():
  def unexpected(block: BlockModel, _context: object) -> None:
    pytest.fail(f"Unexpected load of Block {block.id}")

  event.listen(BlockModel, "load", unexpected)
  try:
    yield
  finally:
    event.remove(BlockModel, "load", unexpected)


def _cleanup(block_ids: list[int]) -> None:
  if not block_ids:
    return
  with TestSession() as db_session:
    db_session.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id = ANY(:ids)"),
      {"ids": block_ids},
    )
    db_session.commit()


def test_exact_behaviors_compose_into_replayable_graph_use(async_runner) -> None:
  register_core_resolvers()
  register_core_organization_behaviors()
  marker = uuid.uuid4().hex
  persisted: list[int] = []

  try:
    with TestSession() as db_session:
      blocks = seed_blocks(
        (
          BlockForm(resolver="core.text.v1", content=f"{marker}: old limit"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: new limit"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: detail"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: measurement"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: service record"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: copied report"),
          BlockForm(resolver="core.text.v1", content=f"{marker}: relayed copy"),
        ),
        db_session,
      )
      ids = tuple(block.id for block in blocks if block.id is not None)
      assert len(ids) == 7
      persisted.extend(ids)
      old, new, detail, evidence, referent, copied, relayed = ids

      db_session.commit()

    supersession = async_runner.run(
      SupersessionBehaviorResolver.record_supersession(
        new,
        old,
      )
    )
    refinement = async_runner.run(
      RefinementBehaviorResolver.record_refinement(
        detail,
        old,
      )
    )
    stance = async_runner.run(
      EvidenceStanceBehaviorResolver.record_evidence_stance(
        evidence,
        new,
        "supports",
      )
    )
    anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
    first_anchor = async_runner.run(anchor(detail, "the service", referent))
    second_anchor = async_runner.run(anchor(detail, "the service", referent))
    first_duplicate = async_runner.run(
      DuplicateAssertionBehaviorResolver.record_duplicate_assertion(
        copied,
        relayed,
      )
    )
    second_duplicate = async_runner.run(
      DuplicateAssertionBehaviorResolver.record_duplicate_assertion(
        relayed,
        old,
      )
    )
    synthesis = async_runner.run(
      SynthesisBehaviorResolver.create_synthesis(
        f"{marker}: reusable synthesis",
        (new, detail, evidence),
      )
    )
    replay = async_runner.run(
      SynthesisBehaviorResolver.create_synthesis(
        f"{marker}: reusable synthesis",
        (evidence, detail, new),
      )
    )
    changed = async_runner.run(
      SynthesisBehaviorResolver.create_synthesis(
        f"{marker}: changed synthesis",
        (new, detail, evidence),
        synthesis.synthesis_block_id,
      )
    )

    assert supersession.created
    assert refinement.created
    assert stance.created
    assert first_anchor.fragment_created and first_anchor.refers_to.created
    assert first_anchor.has_mention and first_anchor.has_mention.created
    assert second_anchor.fragment_block_id == first_anchor.fragment_block_id
    assert not second_anchor.fragment_created
    assert not second_anchor.refers_to.created
    assert first_duplicate.created and second_duplicate.created
    assert replay.synthesis_block_id == synthesis.synthesis_block_id
    assert not replay.synthesis_created
    assert [r.relation_id for r in replay.basis] == [r.relation_id for r in synthesis.basis]
    assert all(r.created for r in synthesis.basis) and not any(
      r.created for r in replay.basis
    )
    assert changed.synthesis_block_id != synthesis.synthesis_block_id
    assert changed.edited is not None and changed.edited.created
    persisted.extend(
      (
        first_anchor.fragment_block_id,
        synthesis.synthesis_block_id,
        changed.synthesis_block_id,
      )
    )

    with pytest.raises(ValueError, match="existing supersedes path"):
      async_runner.run(
        SupersessionBehaviorResolver.record_supersession(
          old,
          new,
        )
      )
    with pytest.raises(ValueError, match="opposite stance"):
      async_runner.run(
        EvidenceStanceBehaviorResolver.record_evidence_stance(
          evidence,
          new,
          "challenges",
        )
      )

    find_path = GraphNavigationRetrievalManager.find_path
    path = async_runner.run(find_path(evidence, old, direction="out", max_hops=2))
    assert path.status == "found"
    assert path.block_path == (evidence, new, old)
    assert path.relation_path == (stance.relation_id, supersession.relation_id)
    limited = async_runner.run(find_path(old, evidence, direction="in", max_hops=1))
    assert limited.status == "limit_reached"
    reverse = async_runner.run(find_path(old, evidence, direction="out"))
    assert reverse.status == "not_found"

    duplicate_components = async_runner.run(
      GraphNavigationRetrievalManager.get_connected_components(
        (copied, old),
        contents=("duplicates assertion",),
      )
    )
    assert duplicate_components.missing_seed_block_ids == ()
    assert not duplicate_components.truncated
    assert duplicate_components.components[0].seed_block_ids == (copied, old)
    assert set(duplicate_components.components[0].member_block_ids) == {
      copied,
      relayed,
      old,
    }
    assert len(duplicate_components.proof_graph.relations) == 2
  finally:
    _cleanup(persisted)


@pytest.mark.parametrize(
  ("record", "kind"),
  [
    (RefinementBehaviorResolver.record_refinement, REFINES_RELATION),
    (SupersessionBehaviorResolver.record_supersession, SUPERSEDES_RELATION),
  ],
)
def test_predecessor_checks_reachability_by_kind_on_cyclic_data(
  async_runner, sql_reads, record, kind
):
  with TestSession() as db, db.begin():
    blocks = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=str(i)) for i in range(12)), db
    )
    ids = [b.id for b in blocks if b.id is not None]
    for left, right in zip(ids[:-2], ids[1:-1], strict=True):
      seed_relation(left, right, kind, db)
    seed_relation(ids[2], ids[1], kind, db)
    seed_relation(ids[0], ids[1], kind, db)
    seed_relation(ids[-2], ids[-1], "other", db)
  try:
    sql_reads.clear()
    with pytest.raises(ValueError, match=f"existing {kind} path"):
      async_runner.run(record(ids[-2], ids[0]))
    assert len(sql_reads) == 2
    sql_reads.clear()
    written = async_runner.run(record(ids[-1], ids[0]))
    assert written.created and len(sql_reads) == 3
    replay = async_runner.run(record(ids[-1], ids[0]))
    assert not replay.created and replay.relation_id == written.relation_id
  finally:
    _cleanup(ids)


def test_relation_guards_preserve_input_order_and_skip_block_hydration(
  async_runner, sql_reads
):
  duplicate = DuplicateAssertionBehaviorResolver.record_duplicate_assertion
  stance = EvidenceStanceBehaviorResolver.record_evidence_stance
  anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
  with TestSession() as db, db.begin():
    rows = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=s) for s in ("exact", "target")), db
    )
    a, b = (r.id for r in rows if r.id is not None)
  try:
    with _without_block_loads():
      assert async_runner.run(duplicate(b, a)).created
      assert not async_runner.run(duplicate(a, b)).created
      assert async_runner.run(stance(a, b, "challenges")).created
      assert not async_runner.run(stance(a, b, "challenges")).created
      result = async_runner.run(anchor(a, "exact", b))
    assert result.fragment_block_id == a and not result.fragment_created
    assert result.refers_to.created and result.has_mention is None
    seed_relation(a, b, "supports")
    with pytest.raises(ValueError, match="opposite stance"):
      async_runner.run(stance(a, b, "supports"))
  finally:
    _cleanup([a, b])
  sql_reads.clear()
  with pytest.raises(ValueError, match="must be different"):
    async_runner.run(duplicate(a, a))
  assert not sql_reads
  for operation in (duplicate(b, a), anchor(b, "text", a)):
    with pytest.raises(OrganizationBlockNotFoundError) as error:
      async_runner.run(operation)
    assert str(error.value) == f"Blocks do not exist: {(b, a)}"


def test_neighborhood_pages_across_both_directions(async_runner, sql_reads):
  read = GraphNavigationRetrievalManager.get_block_neighborhood
  with TestSession() as db, db.begin():
    blocks = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=s) for s in ("center", "a", "b")), db
    )
    ids = [block.id for block in blocks if block.id is not None]
    center, a, b = ids
    older = seed_relation(center, a, "match", db)
    incoming = seed_relation(b, center, "match", db)
    loop = seed_relation(center, center, "match", db)
    newer = seed_relation(center, a, "match", db)
    seed_relation(center, b, "skip", db)

  try:
    sql_reads.clear()
    first = async_runner.run(read(center, contents=("match",), limit=2))
    assert first and [r.id for r in first.graph.relations] == [newer.id, loop.id]
    assert {b.id for b in first.graph.blocks} == {center, a}
    assert first.next_cursor == loop.id
    assert len(sql_reads) == 2

    last = async_runner.run(
      read(center, contents=("match",), limit=2, cursor=first.next_cursor)
    )
    assert last and [r.id for r in last.graph.relations] == [incoming.id, older.id]
    assert last.next_cursor is None
    inbound = async_runner.run(read(center, direction="in"))
    assert inbound and [r.id for r in inbound.graph.relations] == [loop.id, incoming.id]
    empty = async_runner.run(read(b, direction="out", contents=("skip",)))
    assert empty and not empty.graph.relations and [x.id for x in empty.graph.blocks] == [b]

    with TestSession() as db, db.begin():
      partial = db.connection().scalar(
        sqlalchemy.text(
          "INSERT INTO inkcre.relations(from_, content) VALUES (:id, 'x') RETURNING id"
        ),
        {"id": center},
      )
    incomplete = async_runner.run(read(center, limit=1))
    assert (
      incomplete and not incomplete.graph.relations and incomplete.next_cursor == partial
    )
  finally:
    _cleanup(ids)
  assert async_runner.run(read(center)) is None


def test_anchor_keeps_first_path_without_scanning_each_fragment(async_runner, sql_reads):
  anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
  with TestSession() as db:
    texts = ["source", "target", "other"] + ["name"] * 20
    blocks = seed_blocks((BlockForm(resolver="core.text.v1", content=s) for s in texts), db)
    ids = [block.id for block in blocks if block.id is not None]
    source, target, other, *fragments = ids
    matches = fragments[8:10]
    for fragment in fragments:
      seed_relation(source, fragment, HAS_MENTION_RELATION, db)
    # Opposite insertion orders distinguish mention traversal from target traversal.
    references = {
      fragment: seed_relation(
        fragment, target if fragment in matches else other, REFERS_TO_RELATION, db
      )
      for fragment in reversed(fragments)
    }
    db.commit()
  try:
    mentions = async_runner.run(
      RelationService.get(source, include_in=False, content=HAS_MENTION_RELATION)
    )
    expected = next(edge for edge in mentions if edge.to_block_id in matches)
    sql_reads.clear()
    result = async_runner.run(anchor(source, "name", target))
    assert 0 < len(sql_reads) <= 4
    assert result.fragment_block_id == expected.to_block_id and not result.fragment_created
    assert result.has_mention and result.has_mention.relation_id == expected.id
    assert result.refers_to.relation_id == references[expected.to_block_id].id
    assert not result.has_mention.created and not result.refers_to.created
  finally:
    _cleanup(ids)


def test_lineage_keeps_cycle_edges_beyond_the_spanning_tree(async_runner):
  with TestSession() as db, db.begin():
    a, b = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=s) for s in ("before", "after")), db
    )
    assert a.id is not None and b.id is not None
    forward = seed_relation(b.id, a.id, SUPERSEDES_RELATION, db)
  try:
    read = SupersessionBehaviorResolver(a).read_lineage
    # From b the final edge exhausts the budget. From a one direction remains unchecked.
    complete = async_runner.run(read(b.id, max_explored_relations=2))
    assert complete.current_block_ids == (b.id,) and not complete.truncated
    assert async_runner.run(read(a.id, max_explored_relations=2)).truncated
    back = seed_relation(a.id, b.id, SUPERSEDES_RELATION)
    partial = async_runner.run(read(a.id, max_explored_relations=1))
    assert partial.truncated and not partial.current_block_ids
    assert [edge.id for edge in partial.graph.relations] == [back.id]
    cycle = async_runner.run(read(a.id))
    assert cycle.cycle_detected and not cycle.current_block_ids
    assert [edge.id for edge in cycle.graph.relations] == [back.id, forward.id]
    result = async_runner.run(
      GraphNavigationRetrievalManager.get_connected_components(
        (a.id, b.id), contents=(SUPERSEDES_RELATION,)
      )
    )
    assert [edge.id for edge in result.proof_graph.relations] == [back.id]
  finally:
    _cleanup([a.id, b.id])


def test_connected_component_reports_missing_and_bounded_incomplete_proof(
  async_runner,
) -> None:
  marker = uuid.uuid4().hex
  persisted: list[int] = []
  try:
    blocks = [
      seed_block(BlockForm(resolver="core.text.v1", content=f"{marker}:{index}"))
      for index in range(3)
    ]
    ids = tuple(block.id for block in blocks if block.id is not None)
    assert len(ids) == 3
    persisted.extend(ids)
    left, bridge, right = ids

    seed_relation(left, bridge, "duplicates assertion")
    seed_relation(bridge, right, "duplicates assertion")

    result = async_runner.run(
      GraphNavigationRetrievalManager.get_connected_components(
        (left, right, max(ids) + 1_000_000),
        contents=("duplicates assertion",),
        max_explored_blocks=3,
        max_explored_relations=1,
      )
    )
    assert result.truncated
    assert result.missing_seed_block_ids == (max(ids) + 1_000_000,)
    assert len(result.proof_graph.relations) <= 1
  finally:
    _cleanup(persisted)


def test_synthesis_expands_only_when_recent_endpoints_leave_room(async_runner, sql_reads):
  from inkcre_core.business.organization._shared import merge_seed_categories

  with TestSession() as db, db.begin():
    blocks = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=str(i)) for i in range(4)), db
    )
    a, b, c, target = (row.id for row in blocks if row.id is not None)
    seed_relation(a, target, SYNTHESIS_RELATION, db)
    for _ in range(3):
      seed_relation(a, b, "recent", db)
  try:
    sql_reads.clear()
    signals = async_runner.run(SynthesisBehaviorResolver._signals(3))
    assert merge_seed_categories(3, signals, (a,)) == (a, b, target)
    assert len(sql_reads) == 2
    seed_relation(a, c, "recent")
    sql_reads.clear()
    signals = async_runner.run(SynthesisBehaviorResolver._signals(3))
    assert merge_seed_categories(3, signals, (target, b)) == (a, target, c)
    assert len(sql_reads) == 1
  finally:
    _cleanup([a, b, c, target])


def test_synthesis_checks_same_text_candidates_together(async_runner, sql_reads):
  marker = uuid.uuid4().hex
  with TestSession() as db, db.begin():
    blocks = seed_blocks(
      (BlockForm(resolver="core.text.v1", content=marker) for _ in range(16)), db
    )
    ids = [b.id for b in blocks if b.id is not None]
    a, b, extra, previous, *others, exact = ids
    for target in (*others, previous, exact):
      seed_relation(a, target, SYNTHESIS_RELATION, db)
    seed_relation(b, previous, SYNTHESIS_RELATION, db)
    seed_relation(extra, previous, SYNTHESIS_RELATION, db)
    seed_relation(b, exact, SYNTHESIS_RELATION, db)
  try:
    sql_reads.clear()
    with _without_block_loads():
      result = async_runner.run(
        SynthesisBehaviorResolver.create_synthesis(marker, (a, b), previous)
      )
    assert result.synthesis_block_id == exact and not result.synthesis_created
    assert result.edited and result.edited.created
    # Source checks, candidate IDs, their bases and the edit link are batched.
    assert len(sql_reads) <= 5
    assert all(not row.created for row in result.basis)
    seed_relation(b, exact, SYNTHESIS_RELATION)
    with pytest.raises(MultipleResultsFound):
      async_runner.run(SynthesisBehaviorResolver.create_synthesis(marker, (a, b)))
  finally:
    _cleanup(ids)


def test_synthesis_rolls_back_block_and_basis_on_write_failure(async_runner, monkeypatch):
  from inkcre_core.persistence.info_base.repository import RelationRepository
  from inkcre_core.persistence.info_base.uow import graph_uow

  marker = uuid.uuid4().hex

  async def prepare():
    async with graph_uow() as uow:
      return await uow.blocks.create_many(
        tuple(
          BlockForm(resolver="core.text.v1", content=f"{marker}:{index}")
          for index in range(2)
        )
      )

  blocks = async_runner.run(prepare())
  ids = [block.id for block in blocks if block.id is not None]
  original = RelationRepository.create_many

  async def fail_after_insert(self, forms):
    written = await original(self, forms)
    assert len(written) == 2 and all(row.id is not None for row in written)
    raise RuntimeError("injected basis failure")

  async def verify_rollback():
    async with graph_uow() as uow:
      assert await uow.blocks.matching_content("core.text.v1", marker) == ()
      assert await uow.relations.get_outgoing_many(ids) == ()
      assert len(await uow.blocks.get_many(ids)) == 2

  try:
    monkeypatch.setattr(RelationRepository, "create_many", fail_after_insert)
    with pytest.raises(RuntimeError, match="injected basis failure"):
      async_runner.run(SynthesisBehaviorResolver.create_synthesis(marker, ids))
    async_runner.run(verify_rollback())
  finally:
    _cleanup(ids)
