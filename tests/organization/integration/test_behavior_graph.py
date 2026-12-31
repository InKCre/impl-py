"""Real PostgreSQL journey across exact Organization graph effects."""

import asyncio
import json

import pytest
from sqlalchemy.exc import MultipleResultsFound

from inkcre_core.business.ai import AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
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
from inkcre_core.schemas.ai import AssistantMessage
from tests.database import (
  TestSession,
  delete_blocks,
  isolated_config,
  seed_block_ids,
  seed_incomplete_relation,
  seed_relation,
)


from .media import TEXT_CHAT

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


async def test_exact_behaviors_compose_into_replayable_graph_use() -> None:
  register_core_resolvers()
  register_core_organization_behaviors()
  labels = (
    "old limit",
    "new limit",
    "detail",
    "measurement",
    "service record",
    "copied report",
    "relayed copy",
  )
  old, new, detail, evidence, referent, copied, relayed = seed_block_ids(labels)

  supersede = SupersessionBehaviorResolver.record_supersession
  refine = RefinementBehaviorResolver.record_refinement
  stance = EvidenceStanceBehaviorResolver.record_evidence_stance
  anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
  duplicate = DuplicateAssertionBehaviorResolver.record_duplicate_assertion
  synthesize = SynthesisBehaviorResolver.create_synthesis

  supersession = await supersede(new, old)
  assert supersession.created
  assert (await refine(detail, old)).created
  support = await stance(evidence, new, "supports")
  assert support.created
  assert not (await stance(evidence, new, "supports")).created
  with pytest.raises(ValueError, match="opposite stance"):
    await stance(evidence, new, "challenges")

  first_anchor, second_anchor = sorted(
    await asyncio.gather(*(anchor(detail, "the service", referent) for _ in range(2))),
    key=lambda row: not row.fragment_created,
  )
  assert first_anchor.fragment_created and first_anchor.refers_to.created
  assert first_anchor.has_mention and first_anchor.has_mention.created
  assert second_anchor.fragment_block_id == first_anchor.fragment_block_id
  assert not second_anchor.fragment_created
  assert not second_anchor.refers_to.created
  copies = await asyncio.gather(duplicate(copied, relayed), duplicate(relayed, copied))
  assert sorted(row.created for row in copies) == [False, True]
  assert copies[0].relation_id == copies[1].relation_id
  assert (await duplicate(relayed, old)).created

  synthesis, replay = sorted(
    await asyncio.gather(
      synthesize("reusable synthesis", (new, detail, evidence)),
      synthesize("reusable synthesis", (evidence, detail, new)),
    ),
    key=lambda row: not row.synthesis_created,
  )
  changed = await synthesize(
    "changed synthesis", (new, detail, evidence), synthesis.synthesis_block_id
  )
  assert replay.synthesis_block_id == synthesis.synthesis_block_id
  assert not replay.synthesis_created
  assert [r.relation_id for r in replay.basis] == [r.relation_id for r in synthesis.basis]
  assert all(r.created for r in synthesis.basis) and not any(
    r.created for r in replay.basis
  )
  assert changed.synthesis_block_id != synthesis.synthesis_block_id
  assert changed.edited is not None and changed.edited.created

  find_path = GraphNavigationRetrievalManager.find_path
  path = await find_path(evidence, old, direction="out", max_hops=2)
  assert path.status == "found"
  assert path.block_path == (evidence, new, old)
  assert path.relation_path == (support.relation_id, supersession.relation_id)
  limited = await find_path(old, evidence, direction="in", max_hops=1)
  assert limited.status == "limit_reached"
  reverse = await find_path(old, evidence, direction="out")
  assert reverse.status == "not_found"

  duplicate_components = await GraphNavigationRetrievalManager.get_connected_components(
    (copied, old),
    contents=("duplicates assertion",),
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


@pytest.mark.parametrize(
  ("record", "kind"),
  [
    (RefinementBehaviorResolver.record_refinement, REFINES_RELATION),
    (SupersessionBehaviorResolver.record_supersession, SUPERSEDES_RELATION),
  ],
)
async def test_predecessor_checks_reachability_by_kind_on_cyclic_data(record, kind):
  with TestSession.begin() as db:
    ids = seed_block_ids(map(str, range(12)), db)
    for left, right in zip(ids[:-2], ids[1:-1], strict=True):
      seed_relation(left, right, kind, db)
    seed_relation(ids[2], ids[1], kind, db)
    seed_relation(ids[0], ids[1], kind, db)
    seed_relation(ids[-2], ids[-1], "other", db)
    a, b = seed_block_ids(("another source", "another target"), db)
    seed_relation(a, b, kind, db)
  with pytest.raises(ValueError, match=f"existing {kind} path"):
    await record(ids[-2], ids[0])
  written = await record(ids[-1], ids[0])
  assert written.created
  replay = await record(ids[-1], ids[0])
  assert not replay.created and replay.relation_id == written.relation_id

  # Joining the two chains from both ends at once may admit only one bridge.
  bridges = await asyncio.gather(
    record(ids[-2], a), record(b, ids[-1]), return_exceptions=True
  )
  assert sum(isinstance(edge, ValueError) for edge in bridges) == 1
  assert any(not isinstance(edge, BaseException) and edge.created for edge in bridges)


async def test_relation_guards_preserve_input_order():
  duplicate = DuplicateAssertionBehaviorResolver.record_duplicate_assertion
  anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
  with pytest.raises(ValueError, match="must be different"):
    await duplicate(-1, -1)
  for operation in (lambda: duplicate(-1, -2), lambda: anchor(-1, "text", -2)):
    with pytest.raises(OrganizationBlockNotFoundError) as error:
      await operation()
    assert str(error.value) == "Blocks do not exist: (-1, -2)"


async def test_neighborhood_pages_across_both_directions():
  read = GraphNavigationRetrievalManager.get_block_neighborhood
  with TestSession.begin() as db:
    center, a, b = seed_block_ids(("center", "a", "b"), db)
    older = seed_relation(center, a, "match", db)
    incoming = seed_relation(b, center, "match", db)
    loop = seed_relation(center, center, "match", db)
    newer = seed_relation(center, a, "match", db)
    seed_relation(center, b, "skip", db)

  first = await read(center, contents=("match",), limit=2)
  assert first and [r.id for r in first.graph.relations] == [newer.id, loop.id]
  assert {b.id for b in first.graph.blocks} == {center, a}
  assert first.next_cursor == loop.id

  last = await read(center, contents=("match",), limit=2, cursor=first.next_cursor)
  assert last and [r.id for r in last.graph.relations] == [incoming.id, older.id]
  assert last.next_cursor is None
  inbound = await read(center, direction="in")
  assert inbound and [r.id for r in inbound.graph.relations] == [loop.id, incoming.id]
  empty = await read(b, direction="out", contents=("skip",))
  assert empty and not empty.graph.relations and [x.id for x in empty.graph.blocks] == [b]

  partial = seed_incomplete_relation(center, None, "x")
  incomplete = await read(center, limit=1)
  assert incomplete and not incomplete.graph.relations and incomplete.next_cursor == partial
  delete_blocks([center])
  assert await read(center) is None


async def test_anchor_keeps_first_matching_path():
  anchor = ExistingReferentAnchoringBehaviorResolver.anchor_existing_referent
  with TestSession.begin() as db:
    source, target, other, *fragments = seed_block_ids(
      ("source", "target", "other", "name", "name", "name"), db
    )
    matches = fragments[:2]
    for fragment in fragments:
      seed_relation(source, fragment, HAS_MENTION_RELATION, db)
    # Opposite insertion orders distinguish mention traversal from target traversal.
    references = {
      fragment: seed_relation(
        fragment, target if fragment in matches else other, REFERS_TO_RELATION, db
      )
      for fragment in reversed(fragments)
    }
  direct = await anchor(source, "source", target)
  assert direct.fragment_block_id == source and not direct.fragment_created
  assert direct.refers_to.created and direct.has_mention is None

  mentions = await RelationService.get(
    source, include_in=False, content=HAS_MENTION_RELATION
  )
  expected = next(edge for edge in mentions if edge.to_block_id in matches)
  result = await anchor(source, "name", target)
  assert result.fragment_block_id == expected.to_block_id and not result.fragment_created
  assert result.has_mention and result.has_mention.relation_id == expected.id
  assert result.refers_to.relation_id == references[expected.to_block_id].id
  assert not result.has_mention.created and not result.refers_to.created


async def test_synthesis_reuses_only_the_exact_basis():
  marker = "synthesis"
  with TestSession.begin() as db:
    a, b, extra, previous, exact = seed_block_ids([marker] * 5, db)
    seed_relation(a, previous, SYNTHESIS_RELATION, db)
    seed_relation(a, exact, SYNTHESIS_RELATION, db)
    seed_relation(b, previous, SYNTHESIS_RELATION, db)
    seed_relation(extra, previous, SYNTHESIS_RELATION, db)
    seed_relation(b, exact, SYNTHESIS_RELATION, db)
  result = await SynthesisBehaviorResolver.create_synthesis(marker, (a, b), previous)
  assert result.synthesis_block_id == exact and not result.synthesis_created
  assert result.edited and result.edited.created
  assert all(not row.created for row in result.basis)
  seed_relation(b, exact, SYNTHESIS_RELATION)
  with pytest.raises(MultipleResultsFound):
    await SynthesisBehaviorResolver.create_synthesis(marker, (a, b))


async def test_synthesis_rolls_back_block_and_basis_on_write_failure(monkeypatch):
  from inkcre_core.persistence.info_base.repository import RelationRepository
  from inkcre_core.persistence.info_base.uow import graph_uow

  marker = "synthesis"

  ids = seed_block_ids(("first", "second"))
  original = RelationRepository.create_many

  async def fail_after_insert(self, forms):
    await original(self, forms)
    raise RuntimeError("injected basis failure")

  monkeypatch.setattr(RelationRepository, "create_many", fail_after_insert)
  with pytest.raises(RuntimeError, match="injected basis failure"):
    await SynthesisBehaviorResolver.create_synthesis(marker, ids)
  async with graph_uow() as uow:
    assert await uow.blocks.matching_content("core.text.v1", marker) == ()
    assert await uow.relations.get_outgoing_many(ids) == ()
    assert len(await uow.blocks.get_many(ids)) == 2


async def test_automatic_judgments_start_from_their_own_material(monkeypatch, create_agent):
  register_core_resolvers()
  register_core_organization_behaviors()
  agent, _ = create_agent((), 1, (TEXT_CHAT,))
  seen = []

  async def chat(_cls, model, messages, tools, tool_choice):
    seen.append(json.loads(messages[-1].content[0].text)["seed_block"]["id"])
    return AssistantMessage(content="No change")

  monkeypatch.setattr(AIManager, "chat", classmethod(chat))

  with TestSession.begin() as db:
    old, new, more, marked = seed_block_ids(("old", "new", "detail", "proposal"), db)
    seed_relation(old, new, "edited", db)
  await SupersessionBehaviorResolver.record_candidate(marked)
  for owner, expected in (
    (SupersessionBehaviorResolver, [old, new, marked]),
    (SynthesisBehaviorResolver, [old, new]),
    (RefinementBehaviorResolver, [old, new, more, marked]),
  ):
    seen.clear()
    setting = owner.agent_config
    with isolated_config(setting.key):
      await DeploymentConfigService.replace(
        setting.key, setting.schema_id, {"agent": agent}
      )
      await owner.run_automatic(10)
      assert sorted(seen) == sorted(expected)
