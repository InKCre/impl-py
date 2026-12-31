"""Search by file, contour, visual meaning, transcript or acoustic similarity."""

import asyncio
import base64
import re
from dataclasses import dataclass

from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.contracts import (
  AIContentRejected,
  AIRateLimited,
  AIRequestDeclined,
)
from inkcre_core.business.ai.main import AIManager
from inkcre_core.persistence.semantic_retrieval.media import media_uow
from inkcre_core.schemas.media_retrieval import MediaCoverage, MediaReference
from inkcre_core.schemas.pagination import DEFAULT_SEARCH_LIMIT
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.retrieval import (
  FeatureName,
  FeatureError,
  FeatureReason,
  MediaReasonEvidence,
)
from .features import Sample, extract, picture
from .maintenance import MediaReadError, MediaReaderUnavailable, original, read_samples


class MediaSearchError(ValueError):
  """A safe client-facing diagnostic with no submitted material."""


async def _profile(profile: int | None):
  async with media_uow() as repo:
    profiles = await repo.profiles(profile)
  if len(profiles) != 1:
    raise MediaSearchError("Select one configured media embedding profile")
  return profiles[0]


async def coverage(
  profile: int | None,
  block: int | None = None,
  *,
  reason: str | None = None,
  after_block: int | None = None,
  limit: int = DEFAULT_SEARCH_LIMIT,
) -> MediaCoverage:
  selected = await _profile(profile)
  assert selected.id is not None
  resolved = await original(block) if block else None
  async with media_uow() as repo:
    result = await repo.coverage(selected.id, resolved)
    if reason is not None:
      result.matching, result.next_after_block = await repo.targets_by_reason(
        selected.id, reason, after_block, limit
      )
    return result


async def _samples(
  request: MediaReference, profile: int, block: int | None, *, fuse_text: bool
) -> list[Sample]:
  try:
    if request.image_base64:
      data = base64.b64decode(request.image_base64, validate=True)
      return [await asyncio.to_thread(picture, data, region=request.region)]
    if request.audio_base64:
      data = base64.b64decode(request.audio_base64, validate=True)
      return await asyncio.to_thread(extract, "audio", data)
    assert block is not None
    async with media_uow() as repo:
      cached = await repo.reference(profile, block, request.at_ms or 0)
    if cached and not request.region and not fuse_text:
      return [Sample(f) for f in cached]
    items = await read_samples(block, profile)
    if request.region:
      visual = next((item for item in _nearest(items, request.at_ms) if item.jpeg), None)
      if not visual or not visual.jpeg:
        raise MediaSearchError("Reference has no image")
      return [await asyncio.to_thread(picture, visual.jpeg, region=request.region)]
    if items:
      return items
  except (MediaReadError, MediaReaderUnavailable) as error:
    raise MediaSearchError(f"Media reference read failed: {error}") from None
  except Exception:
    raise MediaSearchError("Invalid or unreadable media reference") from None
  raise MediaSearchError("No material for this reference")


def _nearest(items: list[Sample], at_ms: int | None):
  return sorted(items, key=lambda s: abs(s.feature.at_ms - (at_ms or 0)))


def _time(kind: str, at_ms: int | None, excerpt: str | None) -> int | None:
  if kind in ("frame", "sound"):
    return at_ms
  if excerpt and (match := re.match(r"^\[(?:(\d+):)?(\d+):(\d+)(?:\.(\d+))?\]", excerpt)):
    hh, mm, ss, ms = match.groups()
    return ((int(hh or 0) * 60 + int(mm)) * 60 + int(ss)) * 1000 + int(
      ((ms or "") + "000")[:3]
    )
  return None


@dataclass(frozen=True)
class MediaSignals:
  profile: int
  block: int | None
  signals: dict[FeatureName, object]
  errors: list[FeatureError]


async def prepare_media(request: FeatureQuery) -> MediaSignals:
  selected = await _profile(request.profile)
  profile = selected.id
  assert profile is not None
  request.window.for_profile(profile)
  ref = request.reference
  block = await original(ref.block) if ref and ref.block else None
  samples = []
  reference_error = None
  if ref:
    try:
      samples = _nearest(
        await _samples(
          ref,
          profile,
          block,
          fuse_text=bool(request.query and "semantic" in request.features),
        ),
        ref.at_ms,
      )
    except MediaSearchError as error:
      reference_error = str(error)
      # A text channel can still return evidence for an unreadable reference.
      if "words" not in request.features:
        raise
  visual = next((s for s in samples if s.feature.kind in ("image", "frame", "cover")), None)
  acoustic = next((s.feature.sound for s in samples if s.feature.sound), None)
  whole = next(
    (
      s.feature.digest
      for s in samples
      if s.feature.kind in ("image", "cover", "audio", "video")
    ),
    None,
  )
  signals: dict[FeatureName, object] = {}
  issues: dict[FeatureName, str] = {}
  retry_after = None
  modes = request.features

  def offer(mode: FeatureName, value: object):
    if value is not None and mode in modes:
      signals[mode] = value

  if not ref or not ref.region:
    offer("exact", whole)
  if visual:
    offer("duplicate", visual.feature.dhash)
    offer("shape", visual.feature.shape)
  offer("sound", acoustic)
  offer("words", request.query)
  if "semantic" in modes and (visual or not ref):
    cached = visual.feature.embedding if visual else None
    state = visual.feature.state if visual else None
    if visual and visual.jpeg:
      async with media_uow() as repo:
        reused = await repo.reuse(profile, [visual.feature.digest])
      state, cached = reused.get(visual.feature.digest, (state, cached))
    if state == "rejected":
      issues["semantic"] = "rejected"
    elif cached and not request.query:
      offer("semantic", cached)
    elif visual and not visual.jpeg:
      issues["semantic"] = state or "pending"
    else:
      try:
        vector = await AIManager.embed_media(
          selected.ai_model,
          text=request.query,
          image=visual.jpeg if visual else None,
          dimensions=selected.dimensions,
          purpose="query",
        )
        offer("semantic", vector)
      except AIContentRejected:
        issues["semantic"] = "rejected"
      except AIQuotaExceeded:
        issues["semantic"] = "budget"
      except AIRateLimited as error:
        retry_after = error.retry_after
        issues["semantic"] = "rate_limited"
      except AIRequestDeclined:
        issues["semantic"] = "declined"
      except Exception:
        issues["semantic"] = "failed"
  errors = []
  for mode in modes:
    if mode != "lexical" and mode not in signals:
      code = issues.get(mode, "unavailable")
      if code not in (
        "rejected",
        "budget",
        "rate_limited",
        "declined",
        "pending",
        "failed",
      ):
        code = "unavailable"
      errors.append(
        FeatureError.model_validate(
          dict(
            feature=mode,
            code=code,
            message=reference_error or f"Media feature {mode}: {code}",
            retry_after=retry_after if code == "rate_limited" else None,
          )
        )
      )
  return MediaSignals(profile, block, signals, errors)


def media_reasons(hits, profile: int) -> list[FeatureReason]:
  reasons = []
  for hit in hits:
    samples = hit["samples"]
    for sample in samples:
      reasons.append(
        FeatureReason(
          feature=sample["mode"],
          rank=hit["rank"],
          score=sample["similarity"],
          profile=profile,
          matches_total=sample["total"],
          matches_shown=len(samples),
          excerpt=sample["excerpt"],
          evidence=MediaReasonEvidence(
            kind=sample["kind"],
            entity=f"block:{sample['original']}",
            at_ms=_time(sample["kind"], sample["at_ms"], sample["excerpt"]),
            text_block=sample["text_block"],
            copies=sample["copies"],
          ),
        )
      )
  return reasons
