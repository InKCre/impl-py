import logging

from pydantic import Field
from sqlalchemy.exc import ProgrammingError

from inkcre_core.business.ai import AIInputUnavailableError
from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import AIRateLimited
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticIndexPendingError,
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.persistence.feature_retrieval import feature_read_uow
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.semantic_retrieval import QueryEmbedding
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.lexical_retrieval import LexicalTarget
from inkcre_core.schemas.pagination import SearchCursor, InvalidCursor
from inkcre_core.schemas.feature_retrieval import RRF_K, FeatureQuery
from inkcre_core.schemas.retrieval import (
  FeatureError,
  FeatureName,
  FeatureReason,
  LexicalReasonEvidence,
  RetrievalItem,
  RetrievalResult,
)
from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions


logger = logging.getLogger(__name__)


async def read_label(block: BlockModel) -> str | None:
  try:
    return await ResolverManager.get(block).get_label()
  except Exception:
    logger.debug("Retrieval label unavailable for Block %s", block.id, exc_info=True)
    return None


class FeatureResult(RetrievalResult):
  errors: list[FeatureError] | None = None
  next_cursor: SearchCursor | None = None
  empty_lexical: bool = Field(exclude=True)

  @classmethod
  def page(
    cls, items: list[RetrievalItem], cursor: str | None, *, empty_lexical: bool = False
  ):
    return cls(
      items=items,
      status="found" if items else "not_found",
      next_cursor=cursor,
      empty_lexical=empty_lexical,
    )


def _text_item(group: LexicalTarget, rank: int) -> RetrievalItem:
  return RetrievalItem(
    entity=f"block:{group.block.id}",
    label=group.label,
    score=1 / (RRF_K + rank),
    reasons=[
      FeatureReason(
        feature="lexical",
        rank=rank,
        score=match.rank,
        excerpt=match.excerpt,
        matches_total=group.matches_total,
        matches_shown=len(group.matches),
        summary=f"共 {group.matches_total} 条，显示 {len(group.matches)} 条",
        evidence=LexicalReasonEvidence(
          kind=match.evidence, entity=f"block:{match.block.id}"
        ),
      )
      for match in group.matches
    ],
  )


async def _vector_item(
  entity: BlockModel | RelationModel, reason: FeatureReason
) -> RetrievalItem:
  if isinstance(entity, BlockModel):
    ref = f"block:{entity.id}"
    label = await read_label(entity) or ref
  else:
    ref = f"relation:{entity.id}"
    label = f"block:{entity.from_} → {entity.content[:160]} → block:{entity.to_}"
  return RetrievalItem(
    entity=ref, label=label, score=1 / (RRF_K + reason.rank), reasons=[reason]
  )


async def _lexical(
  request: FeatureQuery, blocks: dict[int, BlockModel] | None
) -> FeatureResult:
  window = request.window
  result = await LexicalRetrievalManager.retrieve_targets(
    request.query,
    request.limit,
    filters=request.filters,
    compact=True,
    matches_limit=request.matches_limit,
    rank_evidence=True,
    evidence_for=request.evidence_for,
    window=window,
  )
  if blocks is not None:
    for group in result.groups:
      if group.block.id is not None:
        blocks[group.block.id] = group.block
  items = [
    _text_item(group, rank) for rank, group in enumerate(result.groups, window.offset + 1)
  ]
  return FeatureResult.page(
    items, result.next_cursor, empty_lexical=not items and not window.offset
  )


def _locate(reason: FeatureReason, entity, source: int, start: int, end: int) -> None:
  kind = "block" if isinstance(entity, BlockModel) else "relation"
  reason.evidence = LexicalReasonEvidence(kind="passage", entity=f"{kind}:{source}")
  reason.summary = f"语义命中第 {start + 1} 至 {end} 个字符"


async def _semantic(
  request: FeatureQuery,
  blocks: dict[int, BlockModel] | None,
  prepared: tuple[EmbeddingProfileModel, QueryEmbedding] | None = None,
) -> FeatureResult:
  window = request.window
  profile, vector = prepared or await SemanticRetrievalManager.prepare_query(
    request.query, request.profile, window=window
  )
  result = await SemanticRetrievalManager.retrieve_vector(
    profile,
    vector,
    VectorRetrievalOptions(limit=request.limit, filters=request.filters),
    window,
  )
  items = []
  for rank, match in enumerate(result.matches, window.offset + 1):
    if blocks is not None and match.type == "block" and match.entity.id is not None:
      blocks[match.entity.id] = match.entity
    reason = FeatureReason(
      feature="semantic", rank=rank, score=match.score, profile=result.profile
    )
    if match.passage:
      _locate(
        reason, match.entity, match.passage.source, match.passage.start, match.passage.end
      )
    items.append(await _vector_item(match.entity, reason))
  return FeatureResult.page(items, result.next_cursor)


async def _combined(
  request: FeatureQuery,
  blocks: dict[int, BlockModel] | None,
  prepared: tuple[EmbeddingProfileModel, QueryEmbedding],
) -> FeatureResult:
  window = request.window
  profile, vector = prepared
  assert profile.id is not None
  window = window.for_profile(profile.id)
  async with feature_read_uow() as repository:
    rows = await repository.fused_page(
      request,
      profile,
      vector,
      rules=LexicalRetrievalManager.target_rules(),
      excluded_resolvers=ResolverManager.vector_excluded_resolvers(),
    )
  groups, cursor = window.grouped_page(rows, key=lambda row: row.owner or row.RelationModel)
  items = []
  for matches in groups:
    first = matches[0]
    entity = first.owner or first.RelationModel
    if blocks is not None and isinstance(entity, BlockModel) and entity.id is not None:
      blocks[entity.id] = entity
    item = None
    if first.text_rank is not None:
      group = LexicalRetrievalManager.target(request.query, matches, compact=True)
      item = _text_item(group, first.text_rank)
    if first.vector_rank is not None:
      reason = FeatureReason(
        feature="semantic",
        rank=first.vector_rank,
        score=SemanticRetrievalManager.score(first.distance),
        profile=profile.id,
      )
      if profile.segmented:
        _locate(reason, entity, first.source_id, first.start_offset, first.end_offset)
      if item is None:
        item = await _vector_item(entity, reason)
      elif request.features[0] == "semantic":
        item.reasons.insert(0, reason)
      else:
        item.reasons.append(reason)
    assert item is not None
    item.score = first.rrf
    items.append(item)
  return FeatureResult.page(
    items,
    cursor,
    empty_lexical=not window.offset and (not rows or not rows[0].has_text),
  )


def _error(feature: FeatureName, error: Exception) -> FeatureError:
  if isinstance(error, (SemanticIndexPendingError, AIRateLimited)):
    return FeatureError(feature=feature, code="unavailable", message=str(error))
  if isinstance(error, AIQuotaExceeded):
    return FeatureError(
      feature=feature, code="unavailable", message="AI budget unavailable"
    )
  if isinstance(
    error,
    (
      SemanticRetrievalNotConfiguredError,
      EmbeddingProfileNotFoundError,
      AIInputUnavailableError,
    ),
  ) or (
    isinstance(error, ProgrammingError)
    and getattr(error.orig, "sqlstate", None) in {"42P01", "42703"}
  ):
    return FeatureError(
      feature=feature, code="unavailable", message="Feature retrieval unavailable"
    )
  logger.error("Retrieval feature %s failed", feature, exc_info=error)
  return FeatureError(feature=feature, code="failed", message="Feature retrieval failed")


async def retrieve_features(
  request: FeatureQuery, *, blocks: dict[int, BlockModel] | None = None
) -> FeatureResult:
  errors = []
  prepared = None
  if len(request.features) == 2:
    try:
      prepared = await SemanticRetrievalManager.prepare_query(
        request.query, request.profile, window=request.window
      )
      return await _combined(request, blocks, prepared)
    except InvalidCursor:
      raise
    except Exception as error:
      # Isolate a failed index or provider. A missing lexical table must not
      # hide a working semantic index, or cause a second embedding request.
      combined_error = error
    try:
      page = await _lexical(request, blocks)
    except Exception as error:
      errors.append(_error("lexical", error))
    else:
      page.errors = [_error("semantic", combined_error)]
      return page
    if prepared is None:
      errors.append(_error("semantic", combined_error))
    else:
      try:
        page = await _semantic(request, blocks, prepared)
      except Exception as error:
        errors.append(_error("semantic", error))
      else:
        page.errors = errors
        return page
  else:
    feature = request.features[0]
    try:
      return await (_lexical if feature == "lexical" else _semantic)(request, blocks)
    except InvalidCursor:
      raise
    except Exception as error:
      errors.append(_error(feature, error))
  return FeatureResult(status="failed", items=[], errors=errors, empty_lexical=False)
