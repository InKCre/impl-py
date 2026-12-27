from __future__ import annotations

from dataclasses import dataclass, field
import datetime
import math
import typing

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.business.ai import AIManager, requirements
from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.peer.delegation import PeerCall
from inkcre_core.persistence.semantic_retrieval.uow import (
  semantic_read_uow,
  semantic_retrieval_uow,
)
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  EmbeddingProfileID,
  EmbeddingProfileModel,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.peer import PeerRef
from inkcre_core.schemas.info_base.main import Vector
from inkcre_core.schemas.pagination import RankWindow
from inkcre_core.schemas.semantic_retrieval import (
  BlockSemanticRetrievalMatch,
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


logger = DiagnosticLogger(__name__)

SEMANTIC_RETRIEVAL_CONFIG_KEY = "semantic_retrieval"
SEMANTIC_RETRIEVAL_CONFIG_SCHEMA = "core.semantic_retrieval.config.v1"
SEMANTIC_RETRIEVAL_CAPABILITY = "core.semantic_retrieval.v1"


class SemanticRetrievalError(RuntimeError):
  pass


class SemanticRetrievalNotConfiguredError(SemanticRetrievalError):
  pass


class EmbeddingProfileNotFoundError(SemanticRetrievalError):
  pass


class InvalidSemanticVectorError(SemanticRetrievalError):
  pass


class SemanticRetrievalDelegationError(SemanticRetrievalError):
  pass


class _ProjectionUnavailable(Exception):
  pass


@dataclass(frozen=True)
class _Candidate:
  entity_type: SemanticEntityType
  entity_id: int
  text: str


@dataclass
class _ReportBuilder:
  profile: EmbeddingProfileID
  diagnostic_limit: int
  embedded: int = 0
  unavailable: int = 0
  failed: int = 0
  diagnostics: list[EmbeddingMaintenanceDiagnostic] = field(default_factory=list)

  def record(
    self,
    entity_type: SemanticEntityType,
    entity: int,
    outcome: typing.Literal["unavailable", "failed"],
    reason: str,
  ) -> None:
    if outcome == "unavailable":
      self.unavailable += 1
    else:
      self.failed += 1
    if len(self.diagnostics) < self.diagnostic_limit:
      self.diagnostics.append(
        EmbeddingMaintenanceDiagnostic(
          entity_type=entity_type,
          entity=entity,
          outcome=outcome,
          reason=reason,
        )
      )

  def build(self) -> EmbeddingMaintenanceReport:
    return EmbeddingMaintenanceReport(
      profile=self.profile,
      embedded=self.embedded,
      unavailable=self.unavailable,
      failed=self.failed,
      diagnostics=tuple(self.diagnostics),
    )


_CONFIG = DeploymentConfig(
  SEMANTIC_RETRIEVAL_CONFIG_KEY, SEMANTIC_RETRIEVAL_CONFIG_SCHEMA, SemanticRetrievalConfig
)


class SemanticRetrievalManager:
  """Single use-domain owner for projection, records, ranking and defaults."""

  peer_call = PeerCall(
    SEMANTIC_RETRIEVAL_CAPABILITY,
    "Semantic retrieval",
    SemanticRetrievalDelegationError,
    failures={
      EmbeddingProfileNotFoundError: (404, "embedding-profile-not-found"),
      SemanticRetrievalNotConfiguredError: (409, "semantic-retrieval-not-configured"),
    },
  )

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
    if profile is None:
      async with semantic_read_uow() as repository:
        record, records = await repository.configured_profile(_CONFIG.key)
      config = _CONFIG.restore(record)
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
    return result, model, provider

  @classmethod
  async def can_maintain(cls, profile: EmbeddingProfileID | None = None) -> bool:
    """Return static local Job eligibility without probing the provider."""
    try:
      selected = await cls._load_profile(profile)
    except (SemanticRetrievalNotConfiguredError, EmbeddingProfileNotFoundError):
      return False
    return await AIManager.can_execute(selected.ai_model, requirements.EMBEDDING)

  @classmethod
  async def retrieve(
    cls,
    query: str,
    profile: EmbeddingProfileID | None = None,
    options: VectorRetrievalOptions | None = None,
    *,
    route_to_peer: PeerRef | None = None,
    cursor: str | None = None,
  ) -> SemanticRetrievalResult:
    """Execute locally unless the caller explicitly selects another Peer."""
    request = SemanticRetrievalRequest(
      query=query,
      profile=profile,
      cursor=cursor,
      options=options or VectorRetrievalOptions(),
    )
    return await cls.retrieve_page(request, route_to_peer)

  @classmethod
  async def retrieve_page(
    cls, request: SemanticRetrievalRequest, route_to_peer: PeerRef | None = None
  ) -> SemanticRetrievalResult:
    if route_to_peer is None or route_to_peer == PeerManager.get_current_peer_ref():
      return await cls.retrieve_local(
        request.query,
        request.profile,
        request.options,
        window=request.window,
      )

    return await cls.peer_call.result(
      route_to_peer,
      request.model_dump(mode="json", exclude_none=True),
      SemanticRetrievalResult,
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
    selected, query_vector = await cls.prepare_query(query, profile)
    return await cls.retrieve_vector(selected, query_vector, retrieval_options, window)

  @classmethod
  async def retrieve_vector(
    cls,
    selected: EmbeddingProfileModel,
    query_vector: Vector,
    options: VectorRetrievalOptions,
    window: RankWindow,
  ) -> SemanticRetrievalResult:
    profile_id = cls._profile_id(selected)
    async with semantic_read_uow(ResolverManager.vector_excluded_resolvers()) as repository:
      rows = await repository.retrieve_matches(
        selected, query_vector, options, offset=window.offset
      )
    return cls.match_page(rows, profile_id, window, options.limit)

  @classmethod
  def match_page(
    cls, rows, profile_id: int, window: RankWindow, limit: int
  ) -> SemanticRetrievalResult:
    matches: list[SemanticRetrievalMatch] = [
      BlockSemanticRetrievalMatch(entity=entity, score=cls.score(distance))
      if isinstance(entity, BlockModel)
      else RelationSemanticRetrievalMatch(entity=entity, score=cls.score(distance))
      for entity, distance in rows[:limit]
    ]
    return SemanticRetrievalResult(
      profile=profile_id,
      matches=tuple(matches),
      next_cursor=window.next_cursor(limit, len(rows) > limit),
    )

  @classmethod
  async def prepare_query(
    cls, query: str, profile: EmbeddingProfileID | None
  ) -> tuple[EmbeddingProfileModel, Vector]:
    selected, model, provider = await cls._load_profile_execution(profile)
    (vector,) = await AIManager.embed(
      selected.ai_model, (query,), selected.dimensions, records=(model, provider)
    )
    return selected, vector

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
  async def maintain(
    cls,
    profile: EmbeddingProfileID | None = None,
    options: EmbeddingMaintenanceOptions | None = None,
  ) -> EmbeddingMaintenanceReport:
    """Embed only missing/stale records and resume through durable successes."""
    selected = await cls._load_profile(profile)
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
    selected = await cls._load_profile(profile)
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
    async for batch in cls._batches(profile, options, report, rebuild_cutoff):
      try:
        await cls._embed_and_upsert(profile, batch)
      except Exception as error:
        logger.exception(
          "Semantic embedding batch failed",
          extra={"profile": profile_id, "batch_size": len(batch)},
        )
        for candidate in batch:
          report.record(
            candidate.entity_type, candidate.entity_id, "failed", type(error).__name__
          )
        break
      report.embedded += len(batch)
    return report.build()

  @classmethod
  async def _batches(
    cls,
    profile: EmbeddingProfileModel,
    options: EmbeddingMaintenanceOptions,
    report: _ReportBuilder,
    cutoff: datetime.datetime | None,
  ) -> typing.AsyncIterator[tuple[_Candidate, ...]]:
    """Read one page at a time. Never hold a transaction over projection or inference."""
    remaining = options.max_embeddings
    batch: list[_Candidate] = []
    for kind in ("block", "relation"):
      cursor = 0
      while True:
        async with semantic_retrieval_uow(
          ResolverManager.vector_excluded_resolvers()
        ) as repository:
          page = await repository.pending(
            profile, kind, cursor, options.scan_page_size, cutoff
          )
        for entity in page:
          if entity.id is None:
            raise RuntimeError("Persisted semantic candidate is missing its ID")
          cursor = entity.id
          try:
            text = await cls._project(entity)
          except _ProjectionUnavailable as error:
            report.record(kind, cursor, "unavailable", str(error))
            continue
          except Exception as error:
            logger.exception(
              "Semantic projection failed", extra={"entity_type": kind, "entity": cursor}
            )
            report.record(kind, cursor, "failed", type(error).__name__)
            continue
          batch.append(_Candidate(kind, cursor, text))
          remaining -= 1
          if not remaining:
            yield tuple(batch)
            return
          if len(batch) == options.batch_size:
            yield tuple(batch)
            batch.clear()
        if len(page) < options.scan_page_size:
          break
    if batch:
      yield tuple(batch)

  @staticmethod
  async def _project(entity: BlockModel | RelationModel) -> str:
    try:
      if isinstance(entity, BlockModel):
        resolver = ResolverManager.get(entity)
        if not resolver.vector_index:
          raise _ProjectionUnavailable("vector_index_disabled")
        text = await resolver.get_text()
      else:
        text = await RelationService.get_text(
          entity,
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
  ) -> None:
    vectors = await AIManager.embed(
      profile.ai_model,
      tuple(candidate.text for candidate in candidates),
      profile.dimensions,
    )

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
      await repository.upsert(blocks, relations)

  @staticmethod
  def _profile_id(profile: EmbeddingProfileModel) -> EmbeddingProfileID:
    if profile.id is None:
      raise RuntimeError("Persisted Embedding Profile is missing its ID")
    return profile.id

  @staticmethod
  def score(distance: float) -> float:
    score = 1.0 - distance
    if not math.isfinite(score):
      raise InvalidSemanticVectorError("Cosine score must be finite")
    return min(1.0, max(-1.0, score))
