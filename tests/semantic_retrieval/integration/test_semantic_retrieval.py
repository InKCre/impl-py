"""Real PostgreSQL vertical proof for maintenance, freshness and ranking."""

from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.services import RelationService


import time

import pytest
import sqlalchemy

from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver.text import TextResolver
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
import sys
from inkcre_core.business.graph_retrieval import SemanticPropagation, propagate
from inkcre_core.schemas.graph_retrieval import PropagationOptions
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SEMANTIC_RETRIEVAL_CONFIG_KEY,
  SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
  SemanticRetrievalManager,
)
from tests.database import TestSession
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  BlockEmbeddingModel,
  RelationEmbeddingModel,
  EmbeddingCapability,
  EmbeddingProfileModel,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.semantic_retrieval import (
  EmbeddingMaintenanceOptions,
  VectorRetrievalOptions,
)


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


async def _cleanup(
  provider_id: int | None,
  profile_id: int | None,
  block_ids: tuple[int, ...],
  previous_config,
) -> None:
  with TestSession() as db:
    if block_ids:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id = ANY(:ids)"),
        {"ids": list(block_ids)},
      )
    if profile_id is not None:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.block_embeddings WHERE profile = :profile"),
        {"profile": profile_id},
      )
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.relation_embeddings WHERE profile = :profile"),
        {"profile": profile_id},
      )
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.embedding_profiles WHERE id = :profile"),
        {"profile": profile_id},
      )
    if provider_id is not None:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.ai_models WHERE provider = :provider"),
        {"provider": provider_id},
      )
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.ai_providers WHERE id = :provider"),
        {"provider": provider_id},
      )
    db.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.configs WHERE key = :key"),
      {"key": SEMANTIC_RETRIEVAL_CONFIG_KEY},
    )
    db.commit()
  if previous_config is not None:
    await DeploymentConfigService.replace(
      previous_config.key, previous_config.schema_id, previous_config.value
    )


def _profile(db, *, managed=False):
  from inkcre_core.business.ai.dialects import heroku

  provider = AIProviderModel(
    name="Semantic retrieval integration provider",
    dialect="core.heroku-inference.v2" if managed else "core.openai-compatible.v1",
    config={} if managed else {"api_key": "unused"},
  )
  db.add(provider)
  db.flush()
  provider_id = provider.id
  assert provider_id is not None
  model = AIModelModel(
    provider=provider_id,
    native_model_id=heroku.MODEL if managed else "semantic-retrieval-integration-model",
    capabilities=(
      EmbeddingCapability(
        input_modalities=["text"],
        output_modalities=["vector"],
      ),
    ),
  )
  db.add(model)
  db.flush()
  assert model.id is not None
  profile = EmbeddingProfileModel(
    name="Semantic retrieval integration profile",
    ai_model=model.id,
    dimensions=1024 if managed else 3,
    segmented=managed,
  )
  db.add(profile)
  db.flush()
  profile_id = profile.id
  assert profile_id is not None

  return provider_id, profile_id


def test_real_maintenance_freshness_and_global_retrieval(async_runner, monkeypatch):
  monkeypatch.setitem(sys.modules, "inkcre_core.business.retrieval_program", None)
  register_core_resolvers()
  previous_config = async_runner.run(
    DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY)
  )
  provider_id: int | None = None
  profile_id: int | None = None
  block_ids: list[int] = []
  try:
    with TestSession() as db:
      provider_id, profile_id = _profile(db)

      unavailable = BlockModel(resolver="core.image.v1", content="not-read")
      alpha = BlockModel(resolver="core.text.v1", content=f"{ALPHA} systems")
      beta = BlockModel(resolver="core.text.v1", content=f"{BETA} knowledge")
      distractor = BlockModel(
        resolver="core.text.v1",
        content=f"{DISTRACTOR} unrelated",
      )
      db.add_all((unavailable, alpha, beta, distractor))
      db.flush()
      assert unavailable.id is not None
      assert alpha.id is not None
      assert beta.id is not None
      assert distractor.id is not None
      block_ids.extend((unavailable.id, alpha.id, beta.id, distractor.id))
      relation = RelationModel(from_=alpha.id, to_=beta.id, content="owns")
      db.add(relation)
      db.commit()
      db.refresh(relation)
      assert relation.id is not None
      alpha_id = alpha.id
      beta_id = beta.id
      relation_id = relation.id

    async_runner.run(
      DeploymentConfigService.replace(
        SEMANTIC_RETRIEVAL_CONFIG_KEY,
        SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
        {"default_profile": profile_id},
      )
    )

    async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
      assert dimensions == 3
      return tuple(_vector(text) for text in inputs)

    monkeypatch.setattr(AIManager, "embed", classmethod(embed))
    maintenance = async_runner.run(
      SemanticRetrievalManager.maintain(
        options=EmbeddingMaintenanceOptions(
          max_embeddings=10_000,
          batch_size=4,
          scan_page_size=1,
        )
      )
    )
    assert maintenance.unavailable >= 1
    assert maintenance.embedded >= 4

    result = async_runner.run(
      SemanticRetrievalManager.retrieve(
        f"find {ALPHA}",
        options=VectorRetrievalOptions(limit=3),
      )
    )
    assert [(match.type, match.entity.id) for match in result.matches] == [
      ("block", alpha_id),
      ("relation", relation_id),
      ("block", beta_id),
    ]
    assert result.matches[0].score > result.matches[1].score > result.matches[2].score

    async def propagation(profile=None, **options):
      strategy = await SemanticPropagation.create(
        f"find {ALPHA}", similarity=True, profile=profile, use_model=False
      )
      result = await propagate(
        PropagationOptions.model_validate({"direction": "out", "depth": 1, **options}),
        {alpha_id: 1.0},
        strategy=strategy,
      )
      return result, strategy

    attenuated, strategy = async_runner.run(propagation())
    assert strategy.deterministic
    assert strategy.similarity_missing == 0
    (item,) = attenuated.items
    assert item.entity == f"block:{beta_id}"
    assert item.score == pytest.approx(0.4875, abs=1e-7)
    missing_profile, strategy = async_runner.run(propagation(2**63 - 1))
    assert strategy.similarity_missing == 1
    assert missing_profile.items[0].score == 0.5

    blocks_only = async_runner.run(
      SemanticRetrievalManager.retrieve(
        f"find {ALPHA}",
        profile_id,
        VectorRetrievalOptions(
          limit=5,
          min_score=0.5,
          entity_types={"block"},
        ),
      )
    )
    assert [(match.type, match.entity.id) for match in blocks_only.matches] == [
      ("block", alpha_id),
      ("block", beta_id),
    ]

    relation_text = async_runner.run(
      RelationService.get_text(
        RelationModel(
          id=relation_id,
          from_=alpha_id,
          to_=beta_id,
          content="owns",
        )
      )
    )
    assert relation_text == (
      f"subject:\ntext <{ALPHA} systems>\nproperty:\nowns\nvalue:\ntext <{BETA} knowledge>"
    )

    time.sleep(0.002)
    with TestSession() as db:
      alpha_row = db.get(BlockModel, alpha_id)
      assert alpha_row is not None
      alpha_row.content = f"{ALPHA} systems updated"
      db.add(alpha_row)
      db.commit()

    stale = async_runner.run(SemanticRetrievalManager.retrieve(f"find {ALPHA}", profile_id))
    stale_identities = {(match.type, match.entity.id) for match in stale.matches}
    assert ("block", alpha_id) not in stale_identities
    assert ("relation", relation_id) not in stale_identities
    assert ("block", beta_id) in stale_identities

    stale_similarity, strategy = async_runner.run(propagation())
    assert strategy.similarity_missing == 1
    assert stale_similarity.items[0].score == 0.5
    repeated, strategy = async_runner.run(
      propagation(direction="both", depth=2, include_seeds=True)
    )
    assert strategy.similarity_missing == 2
    assert {item.entity: item.score for item in repeated.items} == {
      f"block:{alpha_id}": 1.25,
      f"block:{beta_id}": 0.5,
    }

    refreshed = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
      )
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
    mixed_dimensions = async_runner.run(
      SemanticRetrievalManager.retrieve(f"find {ALPHA}", profile_id)
    )
    assert ("block", beta_id) not in {
      (match.type, match.entity.id) for match in mixed_dimensions.matches
    }
    dimension_repair = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
      )
    )
    assert dimension_repair.embedded == 1

    time.sleep(0.002)
    with TestSession() as db:
      profile_row = db.get(EmbeddingProfileModel, profile_id)
      assert profile_row is not None
      profile_row.name = "Updated semantic retrieval integration profile"
      db.add(profile_row)
      db.commit()
    invalidated = async_runner.run(
      SemanticRetrievalManager.retrieve(f"find {ALPHA}", profile_id)
    )
    assert invalidated.matches == ()
    rebuilt = async_runner.run(
      SemanticRetrievalManager.rebuild(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=10_000, batch_size=4),
      )
    )
    assert rebuilt.embedded >= 4

    with TestSession() as db:
      failure_block = BlockModel(
        resolver="core.text.v1",
        content="semantic-provider-failure-019fad3c",
      )
      db.add(failure_block)
      db.commit()
      db.refresh(failure_block)
      assert failure_block.id is not None
      failure_block_id = failure_block.id
      block_ids.append(failure_block_id)

    async def provider_failure(_cls, model, inputs, dimensions):
      raise RuntimeError("provider unavailable")

    monkeypatch.setattr(AIManager, "embed", classmethod(provider_failure))
    failed = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=1, batch_size=1),
      )
    )
    assert failed.failed == 1
    with TestSession() as db:
      assert db.get(BlockEmbeddingModel, (profile_id, failure_block_id)) is None

    with TestSession() as db:
      second_failure_block = BlockModel(
        resolver="core.text.v1",
        content="semantic-cardinality-failure-019fad3c",
      )
      db.add(second_failure_block)
      db.commit()
      db.refresh(second_failure_block)
      assert second_failure_block.id is not None
      second_failure_block_id = second_failure_block.id
      block_ids.append(second_failure_block_id)

    async def wrong_cardinality(_cls, model, inputs, dimensions):
      assert len(inputs) == 2
      return ((0.0, 0.0, 1.0),)

    monkeypatch.setattr(AIManager, "embed", classmethod(wrong_cardinality))
    invalid_batch = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=2, batch_size=2),
      )
    )
    assert invalid_batch.failed == 2
    with TestSession() as db:
      assert db.get(BlockEmbeddingModel, (profile_id, failure_block_id)) is None
      assert db.get(BlockEmbeddingModel, (profile_id, second_failure_block_id)) is None

    monkeypatch.setattr(AIManager, "embed", classmethod(embed))
    first_resumed_batch = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=1, batch_size=1),
      )
    )
    assert first_resumed_batch.embedded == 1
    second_resumed_batch = async_runner.run(
      SemanticRetrievalManager.maintain(
        profile_id,
        EmbeddingMaintenanceOptions(max_embeddings=10, batch_size=2),
      )
    )
    assert second_resumed_batch.embedded == 1

    async_runner.run(
      DeploymentConfigService.replace(
        SEMANTIC_RETRIEVAL_CONFIG_KEY,
        SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
        {"default_profile": 9_223_372_036_854_775_000},
      )
    )
    with pytest.raises(EmbeddingProfileNotFoundError):
      async_runner.run(SemanticRetrievalManager.retrieve("dangling default"))
  finally:
    async_runner.run(_cleanup(provider_id, profile_id, tuple(block_ids), previous_config))


def test_vector_opt_out_preserves_lexical_retrieval(async_runner, monkeypatch):
  from inkcre_core.business.retrieval_program.host import RetrievalHost

  register_core_resolvers()
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", ResolverManager.RESOLVER_CLS.copy())

  class LocalTextResolver(TextResolver, rso_type="test.vector-opt-out"):
    vector_index = False

  sentinel = "lexicalonlysentinel"
  batches = []

  async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
    batches.extend(inputs)
    return tuple((1.0, 0.0, 0.0) for _ in inputs)

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))
  previous_config = async_runner.run(
    DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY)
  )
  provider_id = profile_id = None
  block_ids: tuple[int, ...] = ()
  try:
    with TestSession() as db:
      provider_id, profile_id = _profile(db)
      private = BlockModel(resolver=LocalTextResolver.__rsotype__, content=sentinel)
      public = BlockModel(resolver="core.text.v1", content="default indexing")
      db.add_all((private, public))
      db.flush()
      assert private.id is not None and public.id is not None
      private_id, public_id = private.id, public.id
      block_ids = (private_id, public_id)
      incoming = RelationModel(from_=public_id, to_=private_id, content="incoming edge")
      outgoing = RelationModel(from_=private_id, to_=public_id, content="outgoing edge")
      db.add_all((incoming, outgoing))
      db.flush()
      assert incoming.id is not None and outgoing.id is not None
      edge_ids = incoming.id, outgoing.id
      db.commit()

    async_runner.run(
      DeploymentConfigService.replace(
        SEMANTIC_RETRIEVAL_CONFIG_KEY,
        SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
        {"default_profile": profile_id},
      )
    )
    async_runner.run(SemanticRetrievalManager.maintain(profile_id))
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
        db.add(
          RelationEmbeddingModel(profile=profile_id, relation=edge, embedding=[1, 0, 0])
        )
      db.commit()

    async def verify():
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
      assert [
        hit[0] for hit in await host.search_projection(index, "ordinary query", 5)
      ] == [f"block:{public_id}"]
      lexical = await host.project(documents, "lexical")
      assert lexical is not None
      assert f"block:{private_id}" in {
        hit[0] for hit in await host.search_projection(lexical, sentinel, 5)
      }
      await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions())
      lexical_result = await LexicalRetrievalManager.retrieve_local(sentinel)
      assert [hit.block.id for hit in lexical_result.matches] == [private_id]

    async_runner.run(verify())
    assert all(sentinel not in text for text in batches)
  finally:
    async_runner.run(_cleanup(provider_id, profile_id, block_ids, previous_config))


def test_selected_batches_revalidate_before_dispatch_and_on_write(
  async_runner, monkeypatch
):
  from inkcre_core.business.semantic_retrieval import SemanticRetrievalError

  register_core_resolvers()
  previous = async_runner.run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  with TestSession() as db:
    provider, profile = _profile(db)
    rows = [BlockModel(resolver="core.text.v1", content=value) for value in (ALPHA, BETA)]
    db.add_all(rows)
    db.commit()
    first, second = [row.id for row in rows]
  sent = []

  async def embed(_cls, model, inputs, dimensions, *, records=None):
    sent.append(inputs)
    if inputs == (BETA,):
      with TestSession() as db:
        db.connection().execute(
          sqlalchemy.text("UPDATE inkcre.blocks SET content='new version' WHERE id=:id"),
          {"id": second},
        )
        db.commit()
    return tuple(_vector(value) for value in inputs)

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))

  def index(batch, allowed=True):
    return async_runner.run(
      SemanticRetrievalManager.index_selected_blocks(
        profile,
        batch,
        eligible=lambda row: allowed,
      )
    )

  try:
    with pytest.raises(SemanticRetrievalError):
      index({first: ALPHA}, False)
    with pytest.raises(SemanticRetrievalError):
      index({first: ALPHA, second: "outdated"})
    assert not sent
    assert index({first: ALPHA}) == 1
    assert index({first: ALPHA}) == 0
    with pytest.raises(SemanticRetrievalError, match="during embedding"):
      index({second: BETA})
    assert sent == [(ALPHA,), (BETA,)]
    with TestSession() as db:
      assert db.connection().execute(
        sqlalchemy.text("SELECT block FROM inkcre.block_embeddings WHERE profile=:id"),
        {"id": profile},
      ).scalars().all() == [first]
  finally:
    async_runner.run(_cleanup(provider, profile, (first, second), previous))


def test_manual_trial_never_schedules_an_unscoped_projection(async_runner):
  from inkcre_core.business.semantic_retrieval import SemanticRetrievalNotConfiguredError

  previous = async_runner.run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  with TestSession() as db:
    provider_id, profile_id = _profile(db)
    provider = db.get(AIProviderModel, provider_id)
    assert provider is not None
    provider.dialect = "core.heroku-inference.v1"
    provider.config = {}
    db.commit()
  try:
    async_runner.run(
      DeploymentConfigService.replace(
        SEMANTIC_RETRIEVAL_CONFIG_KEY,
        SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
        {"default_profile": profile_id},
      )
    )
    for selection in (None, profile_id):
      assert not async_runner.run(SemanticRetrievalManager.can_maintain(selection))
      with pytest.raises(SemanticRetrievalNotConfiguredError):
        async_runner.run(SemanticRetrievalManager.maintain(selection))
      with pytest.raises(SemanticRetrievalNotConfiguredError):
        async_runner.run(SemanticRetrievalManager.rebuild(selection))
    with pytest.raises(SemanticRetrievalNotConfiguredError):
      async_runner.run(SemanticRetrievalManager.prepare_query("private", None))
  finally:
    async_runner.run(_cleanup(provider_id, profile_id, (), previous))


def test_segmented_profile_tracks_direct_writes_and_rejects_late_vectors(
  async_runner, monkeypatch
):
  from inkcre_core.business.feature_retrieval import retrieve_features
  from inkcre_core.schemas.feature_retrieval import FeatureQuery
  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  register_core_resolvers()
  run = async_runner.run
  previous = run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  ids = []
  sent: list[str] = []
  with TestSession() as db:
    provider_id, profile_id = _profile(db)
    a = BlockModel(resolver="core.text.v1", content="archive " + "x" * 2500 + "\n" + ALPHA)
    b = BlockModel(resolver="core.text.v1", content=BETA)
    db.add_all([a, b])
    db.flush()
    assert a.id and b.id
    ids.extend((a.id, b.id))
    db.add(RelationModel(from_=a.id, to_=b.id, content="owns"))
    db.flush()
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=true WHERE id=:id"),
      {"id": profile_id},
    )
    db.commit()

  def update(content):
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("UPDATE inkcre.blocks SET content=:content WHERE id=:id"),
        {"content": content, "id": ids[0]},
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

  def matches():
    return run(
      SemanticRetrievalManager.retrieve_local(
        ALPHA, profile_id, VectorRetrievalOptions(min_score=0.9)
      )
    ).matches

  try:
    assert profile_id in run(pending())
    run(LexicalRetrievalManager.maintain(materialize_missing=False))
    run(maintain(profile_id, EmbeddingMaintenanceOptions(max_embeddings=1)))
    assert profile_id in run(pending())
    run(maintain(profile_id))
    assert profile_id not in run(pending())
    hits = matches()
    assert len(hits) == 2 and hits[0].entity.id == a.id
    assert hits[0].passage and hits[0].passage.start > 2000
    assert hits[1].type == "relation" and hits[1].entity.id
    relation = hits[1].entity.id
    reader = run(SemanticRetrievalManager.relation_similarity_reader(ALPHA, profile_id))
    assert run(reader((relation,)))[relation] == pytest.approx(0.95)
    result = run(
      retrieve_features(
        FeatureQuery(query=ALPHA, profile=profile_id, features=("lexical", "semantic"))
      )
    )
    assert not result.errors
    assert result.items[0].entity == f"block:{a.id}"
    assert {r.feature for r in result.items[0].reasons} == {"semantic", "lexical"}
    sent.clear()
    update("archive " + "x" * 2500 + "\n" + ALPHA + " edited")
    assert not matches() and not run(reader((relation,)))
    run(LexicalRetrievalManager.maintain(materialize_missing=False))
    run(maintain(profile_id))
    assert matches() and not any("x" * 2000 in item for item in sent)
    update("in flight " + ALPHA)
    run(LexicalRetrievalManager.maintain(materialize_missing=False))
    run(maintain(profile_id))
    assert not matches() and profile_id in run(pending())
    run(LexicalRetrievalManager.maintain(materialize_missing=False))
    run(maintain(profile_id))
    assert not any(hit.type == "block" for hit in matches())
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("DELETE FROM inkcre.blocks WHERE id=:id"), {"id": a.id}
      )
      db.commit()
    assert not matches()
    assert not run(reader((relation,)))
  finally:
    run(_cleanup(provider_id, profile_id, tuple(ids), previous))


def test_automatic_index_and_grouped_representation(
  async_runner, job_execution, monkeypatch
):
  import asyncio
  from inkcre_core.business.job import JobManager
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
  run = async_runner.run
  previous = run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  sent = []
  block_ids = []
  with TestSession() as db:
    provider, profile = _profile(db)
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=true WHERE id=:id"),
      {"id": profile},
    )
    owner = BlockModel(resolver="core.text.v1", content=BETA)
    part = BlockModel(resolver="core.text.v1", content=ALPHA)
    db.add_all((owner, part))
    db.flush()
    assert owner.id and part.id
    block_ids.extend([owner.id, part.id])
    db.add(
      RelationModel(from_=owner.id, to_=part.id, content="core.representation.original")
    )
    db.commit()

  async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
    sent.append((purpose, inputs))
    if "no more budget" in inputs:
      raise AIQuotaExceeded
    return tuple(_vector(text) for text in inputs)

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))

  async def scenario():
    await DeploymentConfigService.replace(
      SEMANTIC_RETRIEVAL_CONFIG_KEY,
      SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
      {"default_profile": profile},
    )
    await JobManager.sync_job_types()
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
                  {"profile": profile, "ids": block_ids},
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
      assert result.items[0].entity == f"block:{owner.id}"
      assert f"block:{part.id}" not in [item.entity for item in result.items]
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

  try:
    run(scenario())
  finally:
    run(_cleanup(provider, profile, tuple(block_ids), previous))


def test_expired_claim_cannot_replace_a_new_attempt(async_runner):
  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  run = async_runner.run
  previous = run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  with TestSession() as db:
    provider, profile = _profile(db)
    item = BlockModel(resolver="core.text.v1", content=ALPHA)
    db.add(item)
    db.flush()
    assert item.id
    identity = item.id
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=true WHERE id=:id"),
      {"id": profile},
    )
    db.commit()

  async def scenario():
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

  try:
    run(scenario())
  finally:
    run(_cleanup(provider, profile, (identity,), previous))


def test_semantic_writeback_skips_a_concurrent_lexical_change(async_runner):
  import asyncio

  from inkcre_core.persistence.semantic_retrieval.segments import segment_uow

  run = async_runner.run
  previous = run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  with TestSession() as db:
    provider, profile = _profile(db)
    items = [BlockModel(resolver="core.text.v1", content=text) for text in (ALPHA, "beta")]
    db.add_all(items)
    db.flush()
    ids = tuple(item.id for item in items if item.id is not None)
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET segmented=true WHERE id=:id"),
      {"id": profile},
    )
    db.commit()

  async def scenario():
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

  try:
    run(scenario())
  finally:
    run(_cleanup(provider, profile, ids, previous))


def test_compact_passages_do_not_round_the_query():
  from inkcre_core.persistence.semantic_retrieval.repository import _passage_distance

  with TestSession() as db:
    query = (1.0, 1.0004)
    stored = sqlalchemy.literal_column("'[1,0]'::halfvec")
    score = _passage_distance(stored, [query])
    actual = db.connection().scalar(sqlalchemy.select(score))
    expected = db.connection().scalar(
      sqlalchemy.text("SELECT '[1,0]'::vector <=> '[1,1.0004]'::vector")
    )
    assert actual == expected


def test_decline_survives_real_job_and_sink_redaction(
  async_runner, job_execution, monkeypatch
):
  from dataclasses import replace
  from uuid import uuid4
  import httpx
  from app.business.sink.system_resources import read_system_resources
  from inkcre_core.business.ai.dialects import heroku
  from inkcre_core.business.job import JobManager
  from inkcre_core.database_contract.jobs import SEMANTIC_MAINTAIN
  from inkcre_core.schemas.job import JobModel, JobStatus

  register_core_resolvers()
  monkeypatch.setenv("INFERENCE_KEY", "private-test-key")
  monkeypatch.setenv("HEROKU_INFERENCE_MONTHLY_USD", "0.001")
  monkeypatch.setattr(heroku, "_TARIFF", replace(heroku._TARIFF, account=uuid4().hex))
  from inkcre_core.libs.obsrv import telemetry

  events = []
  monkeypatch.setattr(
    telemetry, "record_event", lambda name, attrs, **kw: events.append((name, attrs))
  )
  request_id = "a" * 54 + "=="

  async def decline(client, request, **kwargs):
    return httpx.Response(
      403,
      headers={"Server": "CloudFront", "X-Amz-Cf-Id": request_id},
      text="Request blocked private-response",
    )

  monkeypatch.setattr(httpx.AsyncClient, "send", decline)
  run = async_runner.run
  previous = run(DeploymentConfigService.read(SEMANTIC_RETRIEVAL_CONFIG_KEY))
  with TestSession() as db:
    provider, profile = _profile(db, managed=True)
    block = BlockModel(resolver="core.text.v1", content=ALPHA)
    db.add(block)
    db.flush()
    assert block.id is not None
    identity = block.id
    db.commit()
  job_id = None
  try:
    run(JobManager.sync_job_types())
    run(LexicalRetrievalManager.maintain(materialize_missing=False))
    job = run(
      JobManager.create(
        SEMANTIC_MAINTAIN.id, {"profile": profile, "options": {"diagnostic_limit": 1}}
      )
    )
    job_id = job.id
    assert job_id and run(JobManager.run(job_id))
    persisted = run(JobManager.get(job_id))
    assert persisted and persisted.status == JobStatus.FINISHED
    traces = {name: attrs for name, attrs in events if attrs.get("inkcre.job.id") == job_id}
    assert traces["job.execute"]["outcome"] == "partial"
    assert traces["ai.embed"]["inkcre.upstream.request_id"] == request_id
    assert "private-" not in str(traces) and ALPHA not in str(traces)
    data = persisted.state
    assert data["failed"] >= 1 and data["diagnostics"][0]["outcome"] == "failed"
    assert any(g.get("sample_request_id") == request_id for g in data["diagnostic_groups"])
    assert "private-" not in str(data) and ALPHA not in str(data)
    page = run(
      read_system_resources("jobs", id_=str(job_id), cursor=None, limit=1, job_filters=None)
    )
    state = page["results"][0]["state"]
    assert request_id not in str(state)
    assert any(
      g.get("category") == "cloudfront_blocked"
      and g["status"] == 403
      and g["retry_seconds"] == 300
      and g["stage"] == "semantic.embed"
      for g in state["diagnostic_groups"]
    )
  finally:
    if job_id:
      with TestSession() as db:
        db.connection().execute(sqlalchemy.delete(JobModel).filter_by(id=job_id))
        db.commit()
    run(_cleanup(provider, profile, (identity,), previous))
