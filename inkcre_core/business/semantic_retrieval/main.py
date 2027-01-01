from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import datetime
import math
import typing


from .segments import maintain_segments
from inkcre_core.business.ai.segmentation import passages
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.read_failure import report_read_failure
from inkcre_core.business.diagnostics import Diagnostics, DiagnosticContext
from inkcre_core.libs.obsrv.failure import describe_failure
from inkcre_core.libs.obsrv.telemetry import operation
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.persistence.semantic_retrieval.uow import (
  semantic_read_uow,
  semantic_retrieval_uow,
)
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  BlockEmbeddingModel,
  EmbeddingProfileID,
  EmbeddingProfileModel,
  RelationEmbeddingModel,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.pagination import RankWindow
from inkcre_core.schemas.semantic_retrieval import (
  BlockSemanticRetrievalMatch,
  QueryEmbedding,
  EmbeddingMaintenanceDiagnostic,
  EmbeddingMaintenanceOptions,
  EmbeddingMaintenanceReport,
  RelationSemanticRetrievalMatch,
  SemanticEntityType,
  SemanticRetrievalConfig,
  SemanticRetrievalMatch,
  SemanticRetrievalRequest,
  SemanticRetrievalResult,
  VectorRetrievalOptions,
)


SEMANTIC_RETRIEVAL_CONFIG_KEY = "semantic_retrieval"
SEMANTIC_RETRIEVAL_CONFIG_SCHEMA = "core.semantic_retrieval.config.v1"


class SemanticRetrievalError(RuntimeError):
  pass


class SemanticRetrievalNotConfiguredError(SemanticRetrievalError):
  pass


class SemanticIndexPendingError(SemanticRetrievalNotConfiguredError):
  """No indexed text is currently searchable in this space."""


class EmbeddingProfileNotFoundError(SemanticRetrievalError):
  pass


class InvalidSemanticVectorError(SemanticRetrievalError):
  pass


class _ProjectionUnavailable(Exception):
  pass


@dataclass(frozen=True)
class _Candidate:
  entity_type: SemanticEntityType
  entity_id: int
  entity: BlockModel | RelationModel
  text: str


@dataclass(frozen=True)
class _CandidatePage:
  entities: tuple[BlockModel | RelationModel, ...]
  next_cursor: int
  exhausted: bool


@dataclass
class _ReportBuilder:
  profile: EmbeddingProfileID
  diagnostic_limit: int
  embedded: int = 0
  diagnostics: Diagnostics[EmbeddingMaintenanceDiagnostic] = field(init=False)

  def __post_init__(self) -> None:
    self.diagnostics = Diagnostics(self.diagnostic_limit)

  def record(
    self,
    entity_type: SemanticEntityType,
    entity: int,
    outcome: typing.Literal["unavailable", "failed"],
    reason: str,
    context: DiagnosticContext = DiagnosticContext("semantic.project"),
  ) -> None:
    self.diagnostics.add(
      EmbeddingMaintenanceDiagnostic(
        entity_type=entity_type, entity=entity, outcome=outcome, reason=reason
      ),
      context,
    )

  def build(self) -> EmbeddingMaintenanceReport:
    return EmbeddingMaintenanceReport(
      profile=self.profile,
      embedded=self.embedded,
      unavailable=self.diagnostics.count("unavailable"),
      failed=self.diagnostics.count("failed"),
      diagnostics=self.diagnostics.examples,
      diagnostic_groups=self.diagnostics.groups,
      diagnostics_omitted=self.diagnostics.omitted,
    )


DeploymentConfigManager.register_schema(
  SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
  SemanticRetrievalConfig,
  keys=(SEMANTIC_RETRIEVAL_CONFIG_KEY,),
)


_query_cache: ContextVar[dict[tuple, asyncio.Task[QueryEmbedding]] | None] = ContextVar(
  "semantic_query_cache", default=None
)


@contextmanager
def query_execution():
  """Share work between search and graph propagation for one program only."""
  cache: dict[tuple, asyncio.Task[QueryEmbedding]] = {}
  token = _query_cache.set(cache)
  try:
    yield
  finally:
    _query_cache.reset(token)
    for task in cache.values():
      if not task.done():
        task.cancel()


class SemanticRetrievalManager:
  """Single use-domain owner for projection, records, ranking and defaults."""

  @classmethod
  async def get_profile(
    cls, profile_id: EmbeddingProfileID
  ) -> EmbeddingProfileModel | None:
    async with semantic_retrieval_uow() as repository:
      return await repository.get_profile(profile_id)

  @classmethod
  async def list_profiles(cls, *, limit: int | None = None, cursor: int | None = None):
    async with semantic_retrieval_uow() as repository:
      return await repository.list_profiles(limit=limit, cursor=cursor)

  @classmethod
  async def get_default_profile(cls) -> EmbeddingProfileModel:
    return await cls._load_profile(None)

  @classmethod
  async def _load_profile(cls, profile: EmbeddingProfileID | None) -> EmbeddingProfileModel:
    result, _, _ = await cls._load_profile_execution(profile)
    return result

  @classmethod
  async def _load_profile_execution(
    cls, profile: EmbeddingProfileID | None
  ) -> tuple[EmbeddingProfileModel, AIModelModel | None, AIProviderModel | None]:
    implicit = profile is None
    if profile is None:
      async with semantic_read_uow() as repository:
        record, records = await repository.configured_profile(SEMANTIC_RETRIEVAL_CONFIG_KEY)
      config = (
        DeploymentConfigManager.restore_record(record) if record is not None else None
      )
      if config is not None and not isinstance(config, SemanticRetrievalConfig):
        raise TypeError("Semantic retrieval config registry returned the wrong model")
      if config is None or config.default_profile is None:
        raise SemanticRetrievalNotConfiguredError(
          "Semantic retrieval default Profile is not configured"
        )
      profile = config.default_profile
    else:
      records = (None, None, None)
    if records[0] is None:
      # Config validation also accepts legacy, non-canonical integer strings.
      async with semantic_read_uow() as repository:
        records = await repository.profile_execution_records(profile)
    result, model, provider = records
    if result is None:
      raise EmbeddingProfileNotFoundError(f"Embedding Profile {profile} does not exist")
    if implicit and (result.media or AIManager.embedding_mode(provider) == "manual"):
      raise SemanticRetrievalNotConfiguredError(
        "Manual or media embedding profiles cannot be text defaults"
      )
    return result, model, provider

  @classmethod
  async def can_maintain(cls, profile: EmbeddingProfileID | None = None) -> bool:
    """Return static local Job eligibility without probing the provider."""
    try:
      selected = await cls._maintenance_profile(profile)
    except (SemanticRetrievalNotConfiguredError, EmbeddingProfileNotFoundError):
      return False
    return await AIManager.can_execute(
      selected.ai_model,
      AIExecutionRequirement(
        capability="embedding",
        input_modalities=frozenset({"text", "image"} if selected.media else {"text"}),
        output_modalities=frozenset({"vector"}),
      ),
    )

  @classmethod
  async def retrieve(
    cls,
    query: str,
    profile: EmbeddingProfileID | None = None,
    options: VectorRetrievalOptions | None = None,
    *,
    cursor: str | None = None,
  ) -> SemanticRetrievalResult:
    request = SemanticRetrievalRequest(
      query=query,
      profile=profile,
      cursor=cursor,
      options=options or VectorRetrievalOptions(),
    )
    return await cls.retrieve_local(
      request.query, request.profile, request.options, window=request.window
    )

  @classmethod
  async def retrieve_local(
    cls,
    query: str,
    profile: EmbeddingProfileID | None = None,
    options: VectorRetrievalOptions | None = None,
    *,
    window: RankWindow | None = None,
  ) -> SemanticRetrievalResult:
    """Execute exact local retrieval without entering Peer delegation."""
    if not query.strip():
      raise ValueError("query must not be empty")
    retrieval_options = options or VectorRetrievalOptions()
    if window is None:
      window = SemanticRetrievalRequest(
        query=query, profile=profile, options=retrieval_options
      ).window
    selected, query_vector = await cls.prepare_query(query, profile, window=window)
    return await cls.retrieve_vector(selected, query_vector, retrieval_options, window)

  @classmethod
  async def retrieve_vector(
    cls,
    selected: EmbeddingProfileModel,
    query_vector: QueryEmbedding,
    options: VectorRetrievalOptions,
    window: RankWindow,
  ) -> SemanticRetrievalResult:
    profile_id = cls._profile_id(selected)
    async with semantic_read_uow(ResolverManager.vector_excluded_resolvers()) as repository:
      rows = await repository.retrieve_matches(
        selected,
        query_vector,
        options,
        window=window,
        rules=LexicalRetrievalManager.target_rules() if selected.segmented else None,
      )
    return cls.match_page(rows, profile_id, window.for_profile(profile_id))

  @classmethod
  async def prepare_query(
    cls, query: str, profile: EmbeddingProfileID | None, *, window: RankWindow | None = None
  ):
    selected, model, provider = await cls._load_profile_execution(profile)
    if selected.media:
      raise SemanticRetrievalNotConfiguredError(
        "Use the semantic feature with target=media for this profile"
      )
    if window:
      window.for_profile(cls._profile_id(selected))
    cache = _query_cache.get()
    if cache is None or not model or not provider:
      return selected, await cls._embed_query(selected, query, records=(model, provider))
    key = (selected.id, selected.updated_at, model.updated_at, provider.updated_at, query)
    if key not in cache:
      cache[key] = asyncio.create_task(
        cls._embed_query(selected, query, records=(model, provider))
      )
    return selected, await cache[key]

  @classmethod
  def match_page(cls, rows, profile_id: int, window: RankWindow) -> SemanticRetrievalResult:
    page, cursor = window.page(rows)
    matches: list[SemanticRetrievalMatch] = [
      BlockSemanticRetrievalMatch(entity=entity, score=cls.score(distance), passage=passage)
      if isinstance(entity, BlockModel)
      else RelationSemanticRetrievalMatch(
        entity=entity, score=cls.score(distance), passage=passage
      )
      for entity, distance, passage in page
    ]
    return SemanticRetrievalResult(
      profile=profile_id,
      matches=tuple(matches),
      next_cursor=cursor,
    )

  @classmethod
  async def _embed_query(
    cls,
    profile: EmbeddingProfileModel,
    query: str,
    *,
    records: tuple[AIModelModel | None, AIProviderModel | None],
  ) -> QueryEmbedding:
    provider = records[1]
    inputs = (query,)
    if profile.segmented and provider:
      async with semantic_read_uow() as repository:
        if not await repository.has_ready_passages(cls._profile_id(profile)):
          raise SemanticIndexPendingError("Semantic index has no searchable passages yet")
      limit, _ = AIManager.embedding_limits(provider)
      inputs = tuple(part.text for part in passages(query, limit or 2048))
    vectors = await AIManager.embed(
      profile.ai_model, inputs, profile.dimensions, purpose="query", records=records
    )
    for vector in vectors:
      cls._require_non_zero_vector(vector)
    return QueryEmbedding(vectors[0], vectors[1:])

  @classmethod
  async def relation_similarity_reader(
    cls, query: str, profile: EmbeddingProfileID | None
  ) -> typing.Callable[[tuple[int, ...]], typing.Awaitable[dict[int, float]]]:
    """Embed once and compare only requested, current Relation projections."""
    selected, vector = await cls.prepare_query(query, profile)

    async def similarities(ids: tuple[int, ...]) -> dict[int, float]:
      async with semantic_retrieval_uow(
        ResolverManager.vector_excluded_resolvers()
      ) as repository:
        distances = await repository.relation_distances(selected, vector, ids)
      return {identity: cls.score(distance) for identity, distance in distances.items()}

    return similarities

  @classmethod
  async def index_selected_blocks(
    cls,
    profile: EmbeddingProfileID,
    approved: Mapping[int, str],
    *,
    eligible: Callable[[BlockModel], bool],
  ) -> int:
    """Embed one operator-approved batch. Never enumerate relations or other blocks."""
    if not approved:
      return 0
    selected, model, provider = await cls._load_profile_execution(profile)
    if selected.segmented or selected.media:
      raise SemanticRetrievalError("Use automatic maintenance for this profile")
    async with semantic_read_uow(ResolverManager.vector_excluded_resolvers()) as repository:
      rows = await repository.candidate_blocks(
        profile, 0, len(approved), selected=tuple(approved)
      )
    if len(rows) != len(approved) or any(not eligible(block) for block, _ in rows):
      raise SemanticRetrievalError("Selected blocks no longer eligible")
    candidates = []
    for block, record in rows:
      if block.id is None:
        raise SemanticRetrievalError("Missing selected block identity")
      if not cls._block_requires_embedding(selected, block, record, None):
        continue
      text = await cls._project("block", block)
      if text != approved[block.id]:
        raise SemanticRetrievalError("Approved projection changed")
      candidates.append(_Candidate("block", block.id, block, text))
    if candidates:
      await cls._embed_and_upsert(selected, tuple(candidates), records=(model, provider))
    return len(candidates)

  @classmethod
  async def _maintenance_profile(cls, profile: EmbeddingProfileID | None):
    selected, _, provider = await cls._load_profile_execution(profile)
    if AIManager.embedding_mode(provider) != "standard":
      raise SemanticRetrievalNotConfiguredError(
        "Profile does not support bulk indexing here"
      )
    return selected

  @classmethod
  async def maintain(
    cls,
    profile: EmbeddingProfileID | None = None,
    options: EmbeddingMaintenanceOptions | None = None,
  ) -> EmbeddingMaintenanceReport:
    """Embed only missing/stale records and resume through durable successes."""
    selected = await cls._maintenance_profile(profile)
    return await cls._maintain(
      selected,
      options or EmbeddingMaintenanceOptions(),
      rebuild_cutoff=None,
    )

  @classmethod
  async def rebuild(
    cls,
    profile: EmbeddingProfileID | None = None,
    options: EmbeddingMaintenanceOptions | None = None,
  ) -> EmbeddingMaintenanceReport:
    """Re-embed records that were present before this invocation began."""
    selected = await cls._maintenance_profile(profile)
    async with semantic_retrieval_uow() as repository:
      cutoff = await repository.database_now()
    return await cls._maintain(
      selected,
      options or EmbeddingMaintenanceOptions(),
      rebuild_cutoff=cutoff,
    )

  @classmethod
  async def maintain_default(
    cls,
    options: EmbeddingMaintenanceOptions,
  ) -> EmbeddingMaintenanceReport | None:
    """Scheduled no-op when this deployment has no selected default Profile."""
    try:
      return await cls.maintain(options=options)
    except SemanticRetrievalNotConfiguredError:
      return None

  @classmethod
  async def _maintain(
    cls,
    profile: EmbeddingProfileModel,
    options: EmbeddingMaintenanceOptions,
    *,
    rebuild_cutoff: datetime.datetime | None,
  ) -> EmbeddingMaintenanceReport:
    profile_id = cls._profile_id(profile)
    report = _ReportBuilder(profile_id, options.diagnostic_limit)
    if profile.media:
      from inkcre_core.business.media_retrieval.maintenance import maintain_media

      return await maintain_media(
        profile, options, report, rebuild=rebuild_cutoff is not None
      )
    if profile.segmented:
      return await maintain_segments(
        profile, options, report, rebuild=rebuild_cutoff is not None
      )
    batch: list[_Candidate] = []

    async def offer(entity_type: SemanticEntityType, entity) -> bool:
      entity_id = typing.cast(int | None, entity.id)
      if entity_id is None:
        raise RuntimeError("Persisted semantic candidate is missing its ID")
      try:
        text = await cls._project(entity_type, entity)
      except _ProjectionUnavailable as error:
        report.record(entity_type, entity_id, "unavailable", str(error))
        return True
      except Exception as error:
        reason = report_read_failure(
          "semantic.project",
          error,
          profile=profile_id,
          entity=(entity_type, entity_id),
        )
        report.record(
          entity_type,
          entity_id,
          "failed",
          reason or type(error).__name__,
          DiagnosticContext("semantic.project", describe_failure(error)),
        )
        return True
      batch.append(_Candidate(entity_type, entity_id, entity, text))
      if (
        len(batch) >= options.batch_size
        or report.embedded + len(batch) >= options.max_embeddings
      ):
        return await flush()
      return True

    async def flush() -> bool:
      if not batch:
        return True
      current = tuple(batch)
      batch.clear()
      try:
        with operation("semantic.embed_and_store"):
          await cls._embed_and_upsert(profile, current)
      except Exception as error:
        context = DiagnosticContext("semantic.embed_and_store", describe_failure(error))
        for candidate in current:
          report.record(
            candidate.entity_type,
            candidate.entity_id,
            "failed",
            type(error).__name__,
            context,
          )
        return False
      report.embedded += len(current)
      return report.embedded < options.max_embeddings

    for entity_type in typing.cast(tuple[SemanticEntityType, ...], ("block", "relation")):
      cursor = 0
      while report.embedded + len(batch) < options.max_embeddings:
        page = await cls._candidate_page(
          profile,
          entity_type,
          cursor,
          options.scan_page_size,
          rebuild_cutoff,
        )
        cursor = page.next_cursor
        for entity in page.entities:
          if not await offer(entity_type, entity):
            return report.build()
          if report.embedded >= options.max_embeddings:
            return report.build()
        if page.exhausted:
          break
    await flush()
    return report.build()

  @classmethod
  async def _project(
    cls,
    entity_type: SemanticEntityType,
    entity: BlockModel | RelationModel,
  ) -> str:
    try:
      if entity_type == "block":
        resolver_block = typing.cast(BlockModel, entity)
        resolver = ResolverManager.get(resolver_block)
        if not resolver.vector_index:
          raise _ProjectionUnavailable("vector_index_disabled")
        try:
          text = await resolver.get_text()
        finally:
          # The candidate and its page outlive this projection.
          resolver_block.release_hydrated_content()
      else:
        text = await RelationService.get_text(
          typing.cast(RelationModel, entity),
          excluded_resolvers=ResolverManager.vector_excluded_resolvers(),
        )
    except UnknownResolverError as error:
      raise _ProjectionUnavailable("unknown_resolver") from error
    except UnsupportedResolverCapability as error:
      raise _ProjectionUnavailable("unsupported_text") from error
    if text is None or not text.strip():
      raise _ProjectionUnavailable("empty_projection")
    return text

  @classmethod
  async def _embed_and_upsert(
    cls,
    profile: EmbeddingProfileModel,
    candidates: tuple[_Candidate, ...],
    *,
    records: tuple[AIModelModel | None, AIProviderModel | None] | None = None,
  ) -> None:
    vectors = await AIManager.embed(
      profile.ai_model,
      tuple(candidate.text for candidate in candidates),
      profile.dimensions,
      records=records,
    )
    for vector in vectors:
      cls._require_non_zero_vector(vector)

    profile_id = cls._profile_id(profile)
    blocks = []
    relations = []
    for candidate, vector in zip(candidates, vectors, strict=True):
      row = {
        "profile": profile_id,
        candidate.entity_type: candidate.entity_id,
        "embedding": vector,
      }
      (blocks if candidate.entity_type == "block" else relations).append(row)
    async with semantic_retrieval_uow() as repository:
      if records is not None and not await repository.lock_selected(
        profile, [typing.cast(BlockModel, candidate.entity) for candidate in candidates]
      ):
        raise SemanticRetrievalError("Selected blocks changed during embedding")
      await repository.upsert(blocks, relations)

  @classmethod
  async def _candidate_page(
    cls,
    profile: EmbeddingProfileModel,
    entity_type: SemanticEntityType,
    cursor: int,
    page_size: int,
    rebuild_cutoff: datetime.datetime | None,
  ) -> _CandidatePage:
    profile_id = cls._profile_id(profile)
    async with semantic_retrieval_uow(
      ResolverManager.vector_excluded_resolvers()
    ) as repository:
      if entity_type == "block":
        rows = await repository.candidate_blocks(profile_id, cursor, page_size)
        entities = tuple(
          block
          for block, record in rows
          if cls._block_requires_embedding(profile, block, record, rebuild_cutoff)
        )
      else:
        rows = await repository.candidate_relations(profile_id, cursor, page_size)
        entities = tuple(
          relation
          for relation, record, from_updated, to_updated in rows
          if cls._relation_requires_embedding(
            profile, relation, record, (from_updated, to_updated), rebuild_cutoff
          )
        )
    next_cursor = typing.cast(int, rows[-1][0].id) if rows else cursor
    return _CandidatePage(entities, next_cursor, len(rows) < page_size)

  @staticmethod
  def _block_requires_embedding(
    profile: EmbeddingProfileModel,
    block: BlockModel,
    record: BlockEmbeddingModel | None,
    rebuild_cutoff: datetime.datetime | None,
  ) -> bool:
    if record is None:
      return True
    if rebuild_cutoff is not None:
      return record.updated_at < rebuild_cutoff
    return (
      len(record.embedding) != profile.dimensions
      or record.updated_at < profile.updated_at
      or record.updated_at < block.updated_at
    )

  @staticmethod
  def _relation_requires_embedding(
    profile: EmbeddingProfileModel,
    relation: RelationModel,
    record: RelationEmbeddingModel | None,
    endpoint_updated_at: tuple[datetime.datetime, datetime.datetime],
    rebuild_cutoff: datetime.datetime | None,
  ) -> bool:
    if record is None:
      return True
    if rebuild_cutoff is not None:
      return record.updated_at < rebuild_cutoff
    return (
      len(record.embedding) != profile.dimensions
      or record.updated_at < profile.updated_at
      or record.updated_at < relation.updated_at
      or record.updated_at < endpoint_updated_at[0]
      or record.updated_at < endpoint_updated_at[1]
    )

  @staticmethod
  def _profile_id(profile: EmbeddingProfileModel) -> EmbeddingProfileID:
    if profile.id is None:
      raise RuntimeError("Persisted Embedding Profile is missing its ID")
    return profile.id

  @staticmethod
  def _require_non_zero_vector(vector) -> None:
    if not any(value != 0 for value in vector):
      raise InvalidSemanticVectorError("Semantic vectors must be non-zero")

  @staticmethod
  def score(distance: float) -> float:
    score = 1.0 - distance
    if not math.isfinite(score):
      raise InvalidSemanticVectorError("Cosine score must be finite")
    return min(1.0, max(-1.0, score))
