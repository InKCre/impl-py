"""Discover registered sources and maintain resumable, per-sample media evidence."""

import asyncio
from dataclasses import replace
from inkcre_core.business.retrieval import ProjectionIssues
from inkcre_core.schemas.semantic_retrieval import SemanticEntityType

from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import (
  AIContentRejected,
  AIRateLimited,
  AIRequestDeclined,
)
from inkcre_core.business.ai.main import AIManager
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.context import can_execute
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.database_contract.jobs import EmbeddingMaintenanceOptions
from inkcre_core.persistence.semantic_retrieval.media import media_uow
from inkcre_core.persistence.semantic_retrieval.segments import Target
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.business.info_base.read_failure import report_read_failure
from inkcre_core.schemas.info_base.read_failure import (
  DEFERRED_HTTP_REASONS,
  ReadFailure,
  is_read_failure,
)
from inkcre_core.schemas.media_retrieval import Feature

from .features import Sample, extract


def kinds() -> dict[str, str]:
  return {
    key: owner.media_kind
    for key, owner in ResolverManager.RESOLVER_CLS.items()
    if owner.media_kind and can_execute(owner)
  }


async def original(block: int) -> int:
  async with media_uow() as repo:
    return await repo.original(
      block, [key for key, kind in kinds().items() if kind in ("image", "video", "audio")]
    )


class MediaReadError(ValueError):
  """Safe reason for a failure before decoding."""


class MediaReaderUnavailable(ValueError):
  """Another Peer can still process this material immediately."""


class MediaDecodeError(ValueError):
  """The source was readable but its media cannot be decoded."""


async def read_samples(block: int, profile: int) -> list[Sample]:
  try:
    blocks = await BlockService.get_many((block,))
    if not blocks:
      return []
    media = await ResolverManager.get(blocks[0]).media_input()
  except (UnknownResolverError, UnsupportedResolverCapability) as error:
    raise MediaReaderUnavailable("reader_unavailable") from error
  except Exception as error:
    reason = report_read_failure(
      "media.read", error, entity=("block", block), profile=profile
    )
    raise MediaReadError(reason or ReadFailure.UNKNOWN) from None
  if not media:
    return []
  try:
    return await asyncio.to_thread(extract, *media)
  except Exception as error:
    raise MediaDecodeError from error


async def _index(profile: EmbeddingProfileModel, target: Target, remaining: int):
  assert target.block is not None and profile.id is not None
  try:
    samples = await read_samples(target.block, profile.id)
  except MediaDecodeError:
    return [], "decode_failed", None, 0
  except MediaReadError as error:
    reason = str(error)
    repeated = reason in DEFERRED_HTTP_REASONS and target.previous_reason == reason
    return [], reason, 86400 if repeated else 3600, 0
  if not samples:
    return [], "unavailable", None, 0
  digests = [s.feature.digest for s in samples if s.jpeg]
  async with media_uow() as repo:
    cached = await repo.reuse(profile.id, digests)
  output: list[Feature] = []
  reason = None
  retry = None
  calls = 0
  for sample in samples:
    f = sample.feature
    if sample.jpeg and f.digest not in cached and reason is None:
      if calls >= remaining:
        reason, retry = "partial", 0
      else:
        async with media_uow() as repo:
          if not await repo.current([target.attempt], profile.ai_model, profile.dimensions):
            return [], "superseded", 0, calls
        calls += 1
        try:
          vector = await AIManager.embed_media(
            profile.ai_model,
            text=None,
            image=sample.jpeg,
            dimensions=profile.dimensions,
            purpose="document",
          )
          cached[f.digest] = ("ready", vector)
        except AIContentRejected:
          cached[f.digest] = ("rejected", None)
        except AIQuotaExceeded:
          reason, retry = "budget", 3600
        except AIRateLimited as error:
          reason, retry = "rate_limited", error.retry_after
        except AIRequestDeclined:
          reason, retry = "declined", None
        except Exception:
          reason, retry = "failed", 3600 if target.retry else 300
    if sample.jpeg and f.digest in cached:
      state, embedding = cached[f.digest]
      f = replace(f, state=state, embedding=embedding)
    output.append(f)
  if reason is None:
    reason = next(
      (f.state for f in output if f.state in ("rejected", "decode_failed")), None
    )
  return output, reason, retry, calls


async def maintain_media(
  profile: EmbeddingProfileModel,
  options: EmbeddingMaintenanceOptions,
  issues: ProjectionIssues[tuple[SemanticEntityType, int]],
  *,
  rebuild: bool,
) -> int:
  assert profile.id is not None
  async with media_uow() as repo:
    readers = kinds()
    if rebuild:
      await repo.reset(profile.id, list(readers))
    await repo.discover(readers)
  embedded = 0
  remaining = options.max_embeddings
  for _ in range(options.scan_page_size):
    async with media_uow() as repo:
      claimed = await repo.claim(profile.id, 1, media_resolvers=list(kinds()))
    if not claimed:
      break
    target = claimed[0]
    assert target.block is not None
    try:
      features, reason, retry, calls = await _index(profile, target, remaining)
    except MediaReaderUnavailable:
      # Disabled during claim. Release the attempt, keeping the previous samples.
      async with media_uow() as repo:
        await repo.finish(target, [], target.previous_reason, 0)
      continue
    remaining -= calls
    async with media_uow() as repo:
      if await repo.save(target, features, reason, retry):
        if reason is None:
          embedded += 1
        elif reason not in ("partial", "superseded"):
          issues.record(
            ("block", target.block),
            "failed"
            if reason in ("failed", "decode_failed") or is_read_failure(reason)
            else "unavailable",
            reason,
          )
    if not remaining or reason in ("budget", "rate_limited"):
      break
  return embedded
