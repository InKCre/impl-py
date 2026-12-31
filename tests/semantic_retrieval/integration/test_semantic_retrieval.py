"""Real PostgreSQL vertical proof for maintenance, freshness and ranking."""

import sys

import pytest
import sqlalchemy
from sqlmodel import col

from inkcre_core.business.ai import AIManager, OpenAICompatibleDialect
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.graph_retrieval import SemanticPropagation, propagate
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver.text import TextResolver
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import (
  SEMANTIC_RETRIEVAL_CONFIG_KEY,
  SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
  EmbeddingProfileNotFoundError,
  SemanticRetrievalError,
  SemanticRetrievalNotConfiguredError,
  SemanticRetrievalManager,
)
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  BlockEmbeddingModel,
  EmbeddingProfileModel,
  RelationEmbeddingModel,
)
from inkcre_core.schemas.graph_retrieval import PropagationOptions
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.semantic_retrieval import (
  EmbeddingMaintenanceOptions,
  VectorRetrievalOptions,
)
from tests.database import TestSession, seed_block_id, seed_block_ids, seed_relation

pytestmark = pytest.mark.database

ALPHA = "semantic-alpha-019fad3c"
BETA = "semantic-beta-019fad3c"
DISTRACTOR = "semantic-distractor-019fad3c"


def _vector(text: str) -> tuple[float, float, float]:
  if "property:\nowns" in text:
    return (0.95, 0.3122498999, 0.0)
  if ALPHA in text:
    return (1.0, 0.0, 0.0)
  if BETA in text:
    return (0.6, 0.8, 0.0)
  return (0.0, 0.0, 1.0)


async def test_real_maintenance_freshness_and_global_retrieval(
  monkeypatch, embedding_profile
):
  monkeypatch.setitem(sys.modules, "inkcre_core.business.retrieval_program", None)
  register_core_resolvers()
  profile_id = embedding_profile.id
  with TestSession.begin() as db:
    _, alpha_id, beta_id, _ = seed_block_ids(
      [
        BlockForm(resolver="core.image.v1", content="not-read"),
        f"{ALPHA} systems",
        f"{BETA} knowledge",
        f"{DISTRACTOR} unrelated",
      ],
      db,
    )
    relation = seed_relation(alpha_id, beta_id, "owns", db)
  relation_id = relation.id
  assert relation_id is not None

  async def embed(_self, _config, _model, inputs, dimensions):
    assert dimensions == 3
    return tuple(_vector(text) for text in inputs)

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", embed)
  maintenance = await SemanticRetrievalManager.maintain(
    options=EmbeddingMaintenanceOptions(
      max_embeddings=10_000,
      batch_size=4,
      scan_page_size=1,
    )
  )
  assert maintenance.unavailable == 1
  assert maintenance.embedded == 4

  result = await SemanticRetrievalManager.retrieve(
    f"find {ALPHA}",
    options=VectorRetrievalOptions(limit=3),
  )
  assert [(match.type, match.entity.id) for match in result.matches] == [
    ("block", alpha_id),
    ("relation", relation_id),
    ("block", beta_id),
  ]
  assert result.matches[0].score > result.matches[1].score > result.matches[2].score

  async def propagation(profile=None, **options):
    strategy = SemanticPropagation(f"find {ALPHA}", profile=profile)
    result = await propagate(
      PropagationOptions.model_validate({"direction": "out", "depth": 1, **options}),
      {alpha_id: 1.0},
      strategy=strategy,
    )
    return result, strategy

  attenuated, strategy = await propagation()
  assert strategy.similarity_missing == 0
  (item,) = attenuated.items
  assert item.entity == f"block:{beta_id}"
  assert item.score == pytest.approx(0.4875, abs=1e-7)
  missing_profile, strategy = await propagation(2**63 - 1)
  assert strategy.similarity_missing == 1
  assert missing_profile.items[0].score == 0.5

  blocks_only = await SemanticRetrievalManager.retrieve(
    f"find {ALPHA}",
    profile_id,
    VectorRetrievalOptions(
      limit=5,
      min_score=0.5,
      entity_types={"block"},
    ),
  )
  assert [(match.type, match.entity.id) for match in blocks_only.matches] == [
    ("block", alpha_id),
    ("block", beta_id),
  ]

  relation_text = await RelationService.get_text(relation)
  assert relation_text == (
    f"subject:\ntext <{ALPHA} systems>\nproperty:\nowns\nvalue:\ntext <{BETA} knowledge>"
  )

  with TestSession() as db:
    alpha_row = db.get(BlockModel, alpha_id)
    assert alpha_row is not None
    alpha_row.content = f"{ALPHA} systems updated"
    db.add(alpha_row)
    db.commit()

  stale = await SemanticRetrievalManager.retrieve(f"find {ALPHA}", profile_id)
  stale_identities = {(match.type, match.entity.id) for match in stale.matches}
  assert ("block", alpha_id) not in stale_identities
  assert ("relation", relation_id) not in stale_identities
  assert ("block", beta_id) in stale_identities

  stale_similarity, strategy = await propagation()
  assert strategy.similarity_missing == 1
  assert stale_similarity.items[0].score == 0.5
  repeated, strategy = await propagation(direction="both", depth=2, include_seeds=True)
  assert strategy.similarity_missing == 2
  assert {item.entity: item.score for item in repeated.items} == {
    f"block:{alpha_id}": 1.25,
    f"block:{beta_id}": 0.5,
  }

  refreshed = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
  )
  assert refreshed.embedded == 2

  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "UPDATE inkcre.block_embeddings "
        "SET embedding = '[0.6,0.8]'::vector, updated_at = statement_timestamp() "
        "WHERE profile = :profile AND block = :block"
      ),
      {"profile": profile_id, "block": beta_id},
    )
    db.commit()
  for threshold in (None, 0.5):
    mixed_dimensions = await SemanticRetrievalManager.retrieve(
      f"find {ALPHA}", profile_id, VectorRetrievalOptions(min_score=threshold)
    )
    matched = {(match.type, match.entity.id) for match in mixed_dimensions.matches}
    assert ("block", alpha_id) in matched and ("block", beta_id) not in matched
  dimension_repair = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
  )
  assert dimension_repair.embedded == 1

  with TestSession() as db:
    profile_row = db.get(EmbeddingProfileModel, profile_id)
    assert profile_row is not None
    profile_row.name = "Updated semantic retrieval integration profile"
    db.add(profile_row)
    db.commit()
  invalidated = await SemanticRetrievalManager.retrieve(f"find {ALPHA}", profile_id)
  assert invalidated.matches == ()
  rebuilt = await SemanticRetrievalManager.rebuild(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=10_000, batch_size=4),
  )
  assert rebuilt.embedded == 4

  failure_block_id = seed_block_id("semantic-provider-failure-019fad3c")

  async def provider_failure(_self, _config, _model, inputs, dimensions):
    raise RuntimeError("provider unavailable")

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", provider_failure)
  failed = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=1, batch_size=1),
  )
  assert failed.failed == 1
  with TestSession() as db:
    assert db.get(BlockEmbeddingModel, (profile_id, failure_block_id)) is None

  second_failure_block_id = seed_block_id("semantic-cardinality-failure-019fad3c")

  async def wrong_cardinality(_self, _config, _model, inputs, dimensions):
    assert len(inputs) == 2
    return ((0.0, 0.0, 1.0),)

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", wrong_cardinality)
  invalid_batch = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=2, batch_size=2),
  )
  assert invalid_batch.failed == 2
  assert {
    d.entity: d.reason for d in invalid_batch.diagnostics if d.outcome == "failed"
  } == {
    failure_block_id: "AIOutputContractError",
    second_failure_block_id: "AIOutputContractError",
  }
  with TestSession() as db:
    assert db.get(BlockEmbeddingModel, (profile_id, failure_block_id)) is None
    assert db.get(BlockEmbeddingModel, (profile_id, second_failure_block_id)) is None

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", embed)
  first_resumed_batch = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=1, batch_size=1),
  )
  assert first_resumed_batch.embedded == 1
  second_resumed_batch = await SemanticRetrievalManager.maintain(
    profile_id,
    EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
  )
  assert second_resumed_batch.embedded == 1

  await DeploymentConfigService.replace(
    SEMANTIC_RETRIEVAL_CONFIG_KEY,
    SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
    {"default_profile": 9_223_372_036_854_775_000},
  )
  with pytest.raises(EmbeddingProfileNotFoundError):
    await SemanticRetrievalManager.retrieve("dangling default")


async def test_vector_opt_out_preserves_lexical_retrieval(monkeypatch, embedding_profile):
  from inkcre_core.business.retrieval_program.host import RetrievalHost

  register_core_resolvers()
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", ResolverManager.RESOLVER_CLS.copy())

  class LocalTextResolver(TextResolver, rso_type="test.vector-opt-out"):
    vector_index = False

  sentinel = "lexicalonlysentinel"
  batches = []

  async def embed(_self, _config, _model, inputs, dimensions):
    batches.extend(inputs)
    return tuple((1.0, 0.0, 0.0) for _ in inputs)

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", embed)
  profile_id = embedding_profile.id
  with TestSession.begin() as db:
    private_id, public_id = seed_block_ids(
      [
        BlockForm(resolver=LocalTextResolver.__rsotype__, content=sentinel),
        "default indexing",
      ],
      db,
    )
    incoming = seed_relation(public_id, private_id, "incoming edge", db)
    outgoing = seed_relation(private_id, public_id, "outgoing edge", db)
  assert incoming.id is not None and outgoing.id is not None
  edge_ids = incoming.id, outgoing.id

  await SemanticRetrievalManager.maintain(profile_id)
  assert "default indexing" in batches
  assert all(sentinel not in text for text in batches)

  with TestSession() as db:
    assert db.get(BlockEmbeddingModel, (profile_id, public_id)) is not None
    assert db.get(BlockEmbeddingModel, (profile_id, private_id)) is None
    assert all(
      db.get(RelationEmbeddingModel, (profile_id, edge)) is None for edge in edge_ids
    )
    # Simulate embeddings left by a previous version of this Resolver.
    db.add(BlockEmbeddingModel(profile=profile_id, block=private_id, embedding=[1, 0, 0]))
    for edge in edge_ids:
      db.add(RelationEmbeddingModel(profile=profile_id, relation=edge, embedding=[1, 0, 0]))
    db.commit()

  await SemanticRetrievalManager.rebuild(profile_id)
  matches = await SemanticRetrievalManager.retrieve_local("ordinary query", profile_id)
  assert ("block", public_id) in {
    (match.type, match.entity.id) for match in matches.matches
  }
  assert all(
    (
      match.entity.id != private_id
      if match.type == "block"
      else match.entity.id not in edge_ids
    )
    for match in matches.matches
  )
  similarities = await SemanticRetrievalManager.relation_similarity_reader(
    "ordinary query", profile_id
  )
  assert await similarities(edge_ids) == {}

  host = RetrievalHost()
  documents = [
    (f"block:{private_id}", sentinel),
    (f"block:{public_id}", "default indexing"),
    *((f"relation:{edge_id}", f"{sentinel} edge") for edge_id in edge_ids),
  ]
  index = await host.project(documents, "semantic")
  assert index is not None
  assert [hit[0] for hit in await host.search_projection(index, "ordinary query", 5)] == [
    f"block:{public_id}"
  ]
  lexical = await host.project(documents, "lexical")
  assert lexical is not None
  assert f"block:{private_id}" in {
    hit[0] for hit in await host.search_projection(lexical, sentinel, 5)
  }
  await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions())
  lexical_result = await LexicalRetrievalManager.retrieve_local(sentinel)
  assert [hit.block.id for hit in lexical_result.matches] == [private_id]
  assert all(sentinel not in text for text in batches)


async def test_selected_batches_revalidate_before_dispatch_and_on_write(
  monkeypatch, embedding_profile
):
  register_core_resolvers()
  first, second = seed_block_ids((ALPHA, BETA))
  sent = []

  async def embed(_self, _config, _model, inputs, _dimensions):
    sent.append(inputs)
    if inputs == (BETA,):
      with TestSession.begin() as db:
        db.connection().execute(
          sqlalchemy.text("UPDATE inkcre.blocks SET content='new version' WHERE id=:id"),
          {"id": second},
        )
    return tuple(_vector(value) for value in inputs)

  monkeypatch.setattr(OpenAICompatibleDialect, "embed", embed)

  def index(batch, allowed=True):
    return SemanticRetrievalManager.index_selected_blocks(
      embedding_profile.id, batch, eligible=lambda row: allowed
    )

  with pytest.raises(SemanticRetrievalError):
    await index({first: ALPHA}, False)
  with pytest.raises(SemanticRetrievalError):
    await index({first: ALPHA, second: "outdated"})
  assert not sent
  assert await index({first: ALPHA}) == 1
  assert await index({first: ALPHA}) == 0
  with pytest.raises(SemanticRetrievalError, match="during embedding"):
    await index({second: BETA})
  assert sent == [(ALPHA,), (BETA,)]
  with TestSession() as db:
    assert db.scalars(
      sqlalchemy.select(col(BlockEmbeddingModel.block)).where(
        col(BlockEmbeddingModel.profile) == embedding_profile.id
      )
    ).all() == [first]


async def test_manual_trial_never_schedules_an_unscoped_projection(embedding_profile):
  with TestSession.begin() as db:
    model = db.get(AIModelModel, embedding_profile.ai_model)
    assert model is not None
    provider = db.get(AIProviderModel, model.provider)
    assert provider is not None
    provider.dialect = "core.heroku-inference.v1"
    provider.config = {}
  for selection in (None, embedding_profile.id):
    assert not await SemanticRetrievalManager.can_maintain(selection)
    with pytest.raises(SemanticRetrievalNotConfiguredError):
      await SemanticRetrievalManager.maintain(selection)
    with pytest.raises(SemanticRetrievalNotConfiguredError):
      await SemanticRetrievalManager.rebuild(selection)
  with pytest.raises(SemanticRetrievalNotConfiguredError):
    await SemanticRetrievalManager.prepare_query("private", None)


@pytest.fixture
def segmented_profile(embedding_profile):
  with TestSession.begin() as db:
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=true WHERE id=:id"),
      {"id": embedding_profile.id},
    )
  return embedding_profile.id


async def test_segmented_profile_tracks_direct_writes_and_rejects_late_vectors(
  segmented_profile, monkeypatch
):
  from inkcre_core.business.feature_retrieval import retrieve_features
  from inkcre_core.schemas.feature_retrieval import FeatureQuery
  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  register_core_resolvers()
  profile_id = segmented_profile
  sent: list[str] = []
  with TestSession.begin() as db:
    alpha, beta = seed_block_ids(["archive " + "x" * 2500 + "\n" + ALPHA, BETA], db)
    seed_relation(alpha, beta, "owns", db)

  def update(content):
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("UPDATE inkcre.blocks SET content=:content WHERE id=:id"),
        {"content": content, "id": alpha},
      )
      db.commit()

  async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
    if purpose == "document":
      sent.extend(inputs)
      if any("in flight" in part for part in inputs):
        update("final revision " + BETA)
    return tuple(_vector(value) for value in inputs)

  async def pending():
    async with segment_uow() as repo:
      return await repo.pending()

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))
  maintain = SemanticRetrievalManager.maintain

  async def matches():
    return (
      await SemanticRetrievalManager.retrieve_local(
        ALPHA, profile_id, VectorRetrievalOptions(min_score=0.9)
      )
    ).matches

  assert profile_id in await pending()
  await LexicalRetrievalManager.maintain(materialize_missing=False)
  await maintain(profile_id, EmbeddingMaintenanceOptions(max_embeddings=1))
  assert profile_id in await pending()
  await maintain(profile_id)
  assert profile_id not in await pending()
  hits = await matches()
  assert len(hits) == 2 and hits[0].entity.id == alpha
  assert hits[0].passage and hits[0].passage.start > 2000
  assert hits[1].type == "relation" and hits[1].entity.id
  relation = hits[1].entity.id
  reader = await SemanticRetrievalManager.relation_similarity_reader(ALPHA, profile_id)
  assert (await reader((relation,)))[relation] == pytest.approx(0.95)
  result = await retrieve_features(
    FeatureQuery(query=ALPHA, profile=profile_id, features=("lexical", "semantic"))
  )
  assert not result.errors
  assert result.items[0].entity == f"block:{alpha}"
  features = set()
  for reason in result.items[0].reasons:
    assert reason.kind == "feature"
    features.add(reason.feature)
  assert features == {"semantic", "lexical"}
  sent.clear()
  update("archive " + "x" * 2500 + "\n" + ALPHA + " edited")
  assert not await matches() and not await reader((relation,))
  await LexicalRetrievalManager.maintain(materialize_missing=False)
  await maintain(profile_id)
  assert await matches() and not any("x" * 2000 in item for item in sent)
  update("in flight " + ALPHA)
  await LexicalRetrievalManager.maintain(materialize_missing=False)
  await maintain(profile_id)
  assert not await matches() and profile_id in await pending()
  await LexicalRetrievalManager.maintain(materialize_missing=False)
  await maintain(profile_id)
  assert not any(hit.type == "block" for hit in await matches())
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id=:id"), {"id": alpha}
    )
    db.commit()
  assert not await matches()
  assert not await reader((relation,))


async def test_automatic_index_and_grouped_representation(
  segmented_profile, job_execution, monkeypatch
):
  import asyncio
  from inkcre_core.business.semantic_retrieval.job import (
    schedule_automatic_semantic_maintenance,
  )
  from inkcre_core.business.semantic_retrieval.main import query_execution
  from inkcre_core.business.feature_retrieval import retrieve_features
  from inkcre_core.schemas.feature_retrieval import FeatureQuery
  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow
  from inkcre_core.schemas.pagination import InvalidCursor
  from inkcre_core.business.ai.budget import AIQuotaExceeded

  register_core_resolvers()
  profile = segmented_profile
  sent = []
  with TestSession.begin() as db:
    owner, part = seed_block_ids([BETA, ALPHA], db)
    seed_relation(owner, part, "core.representation.original", db)

  async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
    sent.append((purpose, inputs))
    if "no more budget" in inputs:
      raise AIQuotaExceeded
    return tuple(_vector(text) for text in inputs)

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))

  await LexicalRetrievalManager.maintain(materialize_missing=False)
  cold = await retrieve_features(
    FeatureQuery(query=ALPHA, features=("lexical", "semantic"))
  )
  assert cold.items and cold.errors and cold.errors[0].feature == "semantic"
  assert "no searchable passages" in cold.errors[0].message
  assert not sent
  options = EmbeddingMaintenanceOptions()
  assert await schedule_automatic_semantic_maintenance(options)
  async with asyncio.timeout(15):
    while True:
      async with segment_uow() as repo:
        if profile not in await repo.pending():
          # Claims also leave the pending set. Check committed readiness.
          with TestSession() as db:
            if (
              db.connection()
              .execute(
                sqlalchemy.text("""
              SELECT count(*) FROM inkcre_internal.semantic_index_targets
              WHERE profile=:profile AND block=ANY(:ids) AND indexed_at IS NOT NULL
            """),
                {"profile": profile, "ids": [owner, part]},
              )
              .scalar()
              == 2
            ):
              break
      await asyncio.sleep(0.1)
  assert sent and all(purpose == "document" for purpose, _ in sent)
  with query_execution():
    result = await retrieve_features(
      FeatureQuery(query=ALPHA, features=("lexical", "semantic"))
    )
    assert not result.errors
    assert result.items[0].entity == f"block:{owner}"
    assert f"block:{part}" not in [item.entity for item in result.items]
    first = await SemanticRetrievalManager.retrieve(
      ALPHA, options=VectorRetrievalOptions(limit=1)
    )
    assert first.next_cursor
    await SemanticRetrievalManager.relation_similarity_reader(ALPHA, None)
    assert sum(purpose == "query" for purpose, _ in sent) == 1
  with pytest.raises(InvalidCursor):
    await SemanticRetrievalManager.retrieve(
      ALPHA,
      options=VectorRetrievalOptions(limit=1),
      cursor=f"{profile + 1}/" + first.next_cursor.split("/", 1)[1],
    )
  assert sum(purpose == "query" for purpose, _ in sent) == 1
  await retrieve_features(FeatureQuery(query=ALPHA, features=("lexical",)))
  assert sum(purpose == "query" for purpose, _ in sent) == 1
  limited = await retrieve_features(
    FeatureQuery(query="no more budget", features=("lexical", "semantic"))
  )
  assert limited.errors and limited.errors[0].message == "AI budget unavailable"


async def test_automatic_turns_obey_profile_withdrawal(
  segmented_profile, embedding_profile, seed_record, job_execution, monkeypatch
):
  from unittest.mock import AsyncMock
  from inkcre_core.business.job import JobManager
  from inkcre_core.business.semantic_retrieval.job import (
    SEMANTIC_MAINTAIN_JOB_TYPE as kind,
    schedule_automatic_semantic_maintenance as schedule,
  )

  register_core_resolvers()
  first = segmented_profile
  second = seed_record(
    EmbeddingProfileModel(ai_model=embedding_profile.ai_model, dimensions=3, segmented=True)
  ).id
  with TestSession.begin() as db:
    seed_block_ids([ALPHA, BETA, DISTRACTOR], db)
  await LexicalRetrievalManager.maintain()
  embed = AsyncMock(return_value=(_vector(ALPHA),))
  monkeypatch.setattr(AIManager, "embed", embed)
  # Delay only the wake-up. The real worker claims each persisted request below.
  monkeypatch.setattr(JobManager, "notify_worker", AsyncMock())
  options = EmbeddingMaintenanceOptions(max_embeddings=1)

  async def schedule_next(profile):
    assert await schedule(options)
    jobs, _ = await JobManager.list_jobs(type_=kind, limit=1)
    assert jobs[0].parameters["profile"] == profile
    assert jobs[0].id is not None
    return jobs[0].id

  for expected in (first, second):
    assert await JobManager.run(await schedule_next(expected))
  queued = await schedule_next(first)
  assert await schedule_next(first) == queued
  with TestSession.begin() as db:
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=false WHERE id=:p"),
      {"p": first},
    )
  assert await JobManager.run(queued)
  skipped = await JobManager.get(queued)
  assert skipped and skipped.state["skipped"] == "no_longer_due"
  assert embed.await_count == 2
  # An explicit Job still has the original whole-Block maintenance contract.
  manual = await JobManager.create(
    kind, {"profile": first, "options": options.model_dump()}
  )
  assert manual.id is not None and await JobManager.run(manual.id)
  assert embed.await_count == 3
  assert await JobManager.run(await schedule_next(second))
  assert embed.await_count == 4


async def test_expired_claim_cannot_replace_a_new_attempt(segmented_profile):
  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  profile = segmented_profile
  identity = seed_block_id(ALPHA)

  async with segment_uow() as repo:
    first = await repo.claim(profile, 100)
    old = next(t for t in first if t.block == identity)
  async with segment_uow() as repo:
    assert all(t.block != identity for t in await repo.claim(profile, 100))
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("""
        UPDATE inkcre_internal.semantic_index_targets SET due_at=now()-interval '1 second'
        WHERE id=:id
      """),
      {"id": old.id},
    )
    db.commit()
  async with segment_uow() as repo:
    new = next(t for t in await repo.claim(profile, 100) if t.block == identity)
    assert new.attempt != old.attempt
    assert not await repo.finish(old, [], None)
    assert await repo.finish(new, [], "rate_limited", 60)
    assert profile not in await repo.pending()


async def test_semantic_writeback_skips_a_concurrent_lexical_change(segmented_profile):
  import asyncio

  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  profile = segmented_profile
  ids = seed_block_ids((ALPHA, "beta"))
  async with segment_uow() as repo:
    claimed = await repo.claim(profile, 100)
    stable, changing = sorted((t for t in claimed if t.block in ids), key=lambda t: t.id)
  with TestSession() as writer:
    # The lexical trigger invalidates this lease while holding the target row.
    writer.connection().execute(
      sqlalchemy.text("""
        INSERT INTO inkcre.block_lexical_records
          (block, label, text, projected_block_updated_at, search_vector)
        SELECT id, 'updated', 'new', updated_at, to_tsvector('simple', 'new')
        FROM inkcre.blocks WHERE id=:id
      """),
      {"id": changing.block},
    )
    async with segment_uow() as repo:
      assert await repo.finish(stable, [], None)
      # Waiting here would let a writer touching the same pair in reverse
      # order deadlock the entire batch.
      async with asyncio.timeout(5):
        assert not await repo.finish(changing, [], None)
    writer.commit()
  async with segment_uow() as repo:
    fresh = await repo.claim(profile, 100)
    assert all(t.id != stable.id for t in fresh)
    replacement = next(t for t in fresh if t.id == changing.id)
    assert replacement.attempt != changing.attempt
    assert replacement.label == "updated"
    assert not await repo.finish(changing, [], None)
    assert await repo.finish(replacement, [], None)
