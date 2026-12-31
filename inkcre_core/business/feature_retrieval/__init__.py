from sqlalchemy.exc import ProgrammingError

from inkcre_core.business.ai import AIInputUnavailableError
from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import (
  AIContentRejected,
  AIRateLimited,
  AIRequestDeclined,
)
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.media_retrieval.search import (
  MediaSearchError,
  prepare_media,
  media_reasons,
)
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticIndexPendingError,
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.persistence.feature_retrieval import feature_read_uow
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.semantic_retrieval import QueryEmbedding
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.lexical_retrieval import LexicalTarget
from inkcre_core.schemas.pagination import InvalidCursor
from inkcre_core.schemas.feature_retrieval import (
  RRF_K,
  FeatureQuery,
  FeatureResult as FeatureResult,
)
from inkcre_core.schemas.peer import PeerRef
from inkcre_core.business.retrieval_delegation import delegate_features
from inkcre_core.schemas.retrieval import (
  FeatureError,
  FeatureName,
  FeatureReason,
  LexicalReasonEvidence,
  RetrievalItem,
)

logger = DiagnosticLogger(__name__)


async def read_label(block: BlockModel) -> str | None:
  try:
    return await ResolverManager.get(block).get_label()
  except Exception:
    logger.debug("Retrieval label unavailable for Block %s", block.id, exc_info=True)
    return None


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
          kind=match.evidence,
          entity=f"block:{match.block.id}",
          resolver=match.block.resolver,
          label=match.label,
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
    label = (
      f"block:{entity.from_block_id} → {entity.content[:160]} → block:{entity.to_block_id}"
    )
  return RetrievalItem(
    entity=ref, label=label, score=1 / (RRF_K + reason.rank), reasons=[reason]
  )


async def _lexical(
  request: FeatureQuery, blocks: dict[int, BlockModel] | None
) -> FeatureResult:
  window = request.window
  result = await LexicalRetrievalManager.retrieve_targets(
    request.text,
    request.limit,
    filters=request.filters,
    compact=True,
    matches_limit=request.matches_limit,
    rank_evidence=True,
    individual=request.target == "block",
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
    request.text, request.profile, window=window
  )
  result = await SemanticRetrievalManager.retrieve_vector(
    profile,
    vector,
    request.vector_options(),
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
  return FeatureResult.page(items, result.next_cursor, selected_profile=result.profile)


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
      group = LexicalRetrievalManager.target(request.text, matches, compact=True)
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
    selected_profile=profile.id,
    empty_lexical=not window.offset and (not rows or not rows[0].has_text),
  )


def _error(feature: FeatureName, error: Exception) -> FeatureError:
  if isinstance(error, SemanticIndexPendingError):
    return FeatureError(feature=feature, code="pending", message=str(error))
  if isinstance(error, AIRateLimited):
    return FeatureError(
      feature=feature,
      code="rate_limited",
      message=str(error),
      retry_after=error.retry_after,
    )
  if isinstance(error, AIContentRejected):
    return FeatureError(feature=feature, code="rejected", message="AI content rejected")
  if isinstance(error, AIRequestDeclined):
    return FeatureError(feature=feature, code="declined", message="AI request declined")
  if isinstance(error, AIQuotaExceeded):
    return FeatureError(feature=feature, code="budget", message="AI budget unavailable")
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


async def _media(
  request: FeatureQuery,
  blocks: dict[int, BlockModel] | None,
) -> FeatureResult:
  if request.entity_types and "block" not in request.entity_types:
    raise MediaSearchError("Media matches require block entities")
  prepared = await prepare_media(request)
  lexical = "lexical" in request.features
  if not prepared.signals:
    if lexical:
      result = await _lexical(request, blocks)
      result.errors = prepared.errors
      return result
    return FeatureResult(
      status="failed", items=[], errors=prepared.errors, empty_lexical=False
    )
  window = request.window.for_profile(prepared.profile)
  async with feature_read_uow() as repository:
    rows = await repository.media_page(
      request, prepared, rules=LexicalRetrievalManager.target_rules()
    )
  groups, cursor = window.grouped_page(
    rows, key=lambda row: row.owner if lexical else row.BlockModel
  )
  items = []
  for group in groups:
    first = group[0]
    block = first.owner if lexical else first.BlockModel
    if blocks is not None:
      blocks[block.id] = block
    if lexical and first.text_rank is not None:
      item = _text_item(
        LexicalRetrievalManager.target(request.text, group, compact=True), first.text_rank
      )
    else:
      item = RetrievalItem(
        entity=f"block:{block.id}",
        label=await read_label(block),
        score=first.score,
        reasons=[],
      )
    item.score = first.score
    item.reasons.extend(media_reasons(first.media_hits or [], prepared.profile))
    item.reasons.sort(
      key=lambda reason: (
        request.features.index(reason.feature) if reason.kind == "feature" else 0
      )
    )
    items.append(item)
  result = FeatureResult.page(items, cursor, selected_profile=prepared.profile)
  result.errors = prepared.errors or None
  return result


async def is_media_profile(profile: int | None) -> bool:
  if profile is None:
    return False
  selected = await SemanticRetrievalManager.get_profile(profile)
  return bool(selected and selected.media)


async def retrieve_features(
  request: FeatureQuery,
  *,
  blocks: dict[int, BlockModel] | None = None,
  route_to_peer: PeerRef | None = None,
) -> FeatureResult:
  if route_to_peer is not None:
    delegated = await delegate_features(request, route_to_peer)
    if delegated is not None:
      return delegated
  if request.cursor:
    _ = request.window
  if request.uses_media or (
    "semantic" in request.features and await is_media_profile(request.profile)
  ):
    try:
      return await _media(request, blocks)
    except InvalidCursor:
      raise
    except MediaSearchError as error:
      errors = [
        FeatureError(feature=f, code="unavailable", message=str(error))
        for f in request.features
        if f != "lexical"
      ]
      if "lexical" in request.features:
        page = await _lexical(request, blocks)
        page.errors = errors
        return page
      return FeatureResult(status="failed", items=[], errors=errors, empty_lexical=False)
  errors = []
  prepared = None
  if len(request.features) == 2:
    try:
      prepared = await SemanticRetrievalManager.prepare_query(
        request.text, request.profile, window=request.window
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
