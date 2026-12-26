import asyncio
import logging

from pydantic import Field
from sqlalchemy.exc import ProgrammingError

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import (
  EmbeddingProfileNotFoundError,
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.retrieval import (
  FeatureError,
  FeatureName,
  FeatureReason,
  LexicalReasonEvidence,
  RetrievalItem,
  RetrievalResult,
)
from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions

from inkcre_core.business.retrieval import fuse

logger = logging.getLogger(__name__)


async def read_label(block: BlockModel) -> str | None:
  try:
    return await ResolverManager.get(block).get_label()
  except Exception:
    logger.debug("Retrieval label unavailable for Block %s", block.id, exc_info=True)
    return None


async def _lexical(
  request: FeatureQuery, blocks: dict[int, BlockModel] | None
) -> list[RetrievalItem]:
  result = await LexicalRetrievalManager.retrieve_targets(
    request.query,
    request.limit,
    filters=request.filters,
    compact=True,
    matches_limit=request.matches_limit,
    rank_evidence=True,
  )
  if blocks is not None:
    for group in result.groups:
      if group.block.id is not None:
        blocks[group.block.id] = group.block
  return [
    RetrievalItem(
      entity=f"block:{group.block.id}",
      label=group.label,
      score=0,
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
    for rank, group in enumerate(result.groups, 1)
  ]


async def _semantic(
  request: FeatureQuery, blocks: dict[int, BlockModel] | None
) -> list[RetrievalItem]:
  result = await SemanticRetrievalManager.retrieve_local(
    request.query,
    request.profile,
    VectorRetrievalOptions(limit=request.limit, filters=request.filters),
  )
  items = []
  for rank, match in enumerate(result.matches, 1):
    if match.type == "block":
      if blocks is not None and match.entity.id is not None:
        blocks[match.entity.id] = match.entity
      label = await read_label(match.entity) or f"block:{match.entity.id}"
    else:
      relation = match.entity
      label = (
        f"block:{relation.from_block_id} → {relation.content[:160]} → "
        f"block:{relation.to_block_id}"
      )
    items.append(
      RetrievalItem(
        entity=f"{match.type}:{match.entity.id}",
        label=label,
        score=0,
        reasons=[
          FeatureReason(
            feature="semantic", rank=rank, score=match.score, profile=result.profile
          )
        ],
      )
    )
  return items


class FeatureResult(RetrievalResult):
  errors: list[FeatureError] | None = None
  empty_lexical: bool = Field(exclude=True)


async def retrieve_features(
  request: FeatureQuery, *, blocks: dict[int, BlockModel] | None = None
) -> FeatureResult:
  async def run(feature: FeatureName) -> list[RetrievalItem] | FeatureError:
    try:
      retrieve = _lexical if feature == "lexical" else _semantic
      return await retrieve(request, blocks)
    except Exception as error:
      if isinstance(
        error, (SemanticRetrievalNotConfiguredError, EmbeddingProfileNotFoundError)
      ) or (
        isinstance(error, ProgrammingError)
        and getattr(error.orig, "sqlstate", None) in {"42P01", "42703"}
      ):
        return FeatureError(
          feature=feature, code="unavailable", message="Feature retrieval unavailable"
        )
      logger.exception("Retrieval feature %s failed", feature)
      return FeatureError(
        feature=feature, code="failed", message="Feature retrieval failed"
      )

  outcomes = await asyncio.gather(*(run(feature) for feature in request.features))
  errors = [outcome for outcome in outcomes if isinstance(outcome, FeatureError)]
  rankings = [outcome for outcome in outcomes if isinstance(outcome, list)]
  items = fuse(rankings, 60, [1] * len(rankings))[: request.limit]
  return FeatureResult(
    empty_lexical=any(
      feature == "lexical" and outcome == []
      for feature, outcome in zip(request.features, outcomes, strict=True)
    ),
    status="found" if items else "not_found" if rankings else "failed",
    items=items,
    errors=errors or None,
  )
