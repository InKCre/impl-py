"""Discover registered sources and maintain resumable, per-sample media evidence."""

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from inkcre_core.libs.obsrv.failure import Failure, describe_failure
from inkcre_core.business.diagnostics import DiagnosticContext
from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import (
  AIContentRejected,
  AIRateLimited,
  AIRequestDeclined,
)
from inkcre_core.business.ai.main import AIManager
from inkcre_core.business.info_base.resolver.main import ResolverManager
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.context import current_core
from inkcre_core.database_contract.jobs import EmbeddingMaintenanceOptions
from inkcre_core.persistence.semantic_retrieval.media import media_uow
from inkcre_core.persistence.semantic_retrieval.segments import Target
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.business.info_base.read_failure import report_read_failure
from inkcre_core.business.info_base.storage.remote import reuse_storage_reads
from inkcre_core.schemas.info_base.read_failure import (
  ReadFailure,
  is_read_failure,
)
from inkcre_core.schemas.media_retrieval import Feature

from .features import Sample, extract

if TYPE_CHECKING:
  from inkcre_core.business.semantic_retrieval.main import _ReportBuilder


def kinds() -> dict[str, str]:
  return {
    key: owner.media_kind
    for key, owner in ResolverManager.RESOLVER_CLS.items()
    if owner.media_kind
  }


async def original(block: int) -> int:
  async with media_uow() as repo:
    return await repo.original(
      block, [key for key, kind in kinds().items() if kind in ("image", "video", "audio")]
    )


class MediaReadError(ValueError):
  """Safe reason for a failure before decoding."""

  def __init__(self, reason: str, failure: Failure):
    super().__init__(reason)
    self.failure = failure


class MediaDecodeError(ValueError):
  """The source was readable but its media cannot be decoded."""


async def read_samples(block: int, profile: int) -> list[Sample]:
  try:
    blocks = await BlockService.get_many((block,))
    if not blocks:
      return []
    media = await ResolverManager.get(blocks[0]).read_media()
  except Exception as error:
    reason = report_read_failure(
      "media.read", error, entity=("block", block), profile=profile
    )
    raise MediaReadError(reason or ReadFailure.UNKNOWN, describe_failure(error)) from None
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
  except MediaDecodeError as error:
    return [], "decode_failed", None, 0, describe_failure(error)
  except MediaReadError as error:
    reason = str(error)
    slow_retry = reason == ReadFailure.TOO_LARGE or target.previous_reason == reason
    return [], reason, 86400 if slow_retry else 3600, 0, error.failure
  if not samples:
    return [], "unavailable", None, 0, None
  digests = [s.feature.digest for s in samples if s.jpeg]
  async with media_uow() as repo:
    cached = await repo.reuse(profile.id, digests)
  output: list[Feature] = []
  reason = None
  failure: Failure | None = None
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
            return [], "superseded", 0, calls, None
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
        except AIContentRejected as error:
          failure = describe_failure(error)
          cached[f.digest] = ("rejected", None)
        except AIQuotaExceeded as error:
          failure = describe_failure(error)
          reason, retry = "budget", 3600
        except AIRateLimited as error:
          failure = describe_failure(error)
          reason, retry = "rate_limited", error.retry_after
        except AIRequestDeclined as error:
          failure = describe_failure(error)
          reason, retry = "declined", None
        except Exception as error:
          failure = describe_failure(error)
          reason, retry = "failed", 3600 if target.retry else 300
    if sample.jpeg and f.digest in cached:
      state, embedding = cached[f.digest]
      f = replace(f, state=state, embedding=embedding)
    output.append(f)
  if reason is None:
    reason = next(
      (f.state for f in output if f.state in ("rejected", "decode_failed")), None
    )
  return output, reason, retry, calls, failure


@reuse_storage_reads()
async def maintain_media(
  profile: EmbeddingProfileModel,
  options: EmbeddingMaintenanceOptions,
  report: "_ReportBuilder",
  *,
  rebuild: bool,
):
  assert profile.id is not None
  async with media_uow() as repo:
    if rebuild:
      await repo.reset(profile.id)
    await repo.discover(kinds())
  paused = frozenset() if rebuild else current_core().options.paused_index_storage_ids
  remaining = options.max_embeddings
  for _ in range(options.scan_page_size):
    async with media_uow() as repo:
      claimed = await repo.claim(profile.id, 1, paused_storages=paused)
    if not claimed:
      break
    target = claimed[0]
    assert target.block is not None
    features, reason, retry, calls, failure = await _index(profile, target, remaining)
    remaining -= calls
    async with media_uow() as repo:
      if await repo.save(target, features, reason, retry):
        if reason is None:
          report.embedded += 1
        elif reason not in ("partial", "superseded"):
          report.record(
            "block",
            target.block,
            "failed"
            if reason in ("failed", "decode_failed") or is_read_failure(reason)
            else "unavailable",
            reason,
            DiagnosticContext(
              "media.read"
              if is_read_failure(reason) or reason == "unavailable"
              else "media.decode"
              if reason == "decode_failed"
              else "media.embed",
              failure,
              retry,
            ),
          )
    if not remaining or reason in ("budget", "rate_limited"):
      break
  return report.build()
