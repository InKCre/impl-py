"""Maintain segmented profiles from already materialized Resolver projections."""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from itertools import islice
from hashlib import sha256

from inkcre_core.business.ai import AIManager
from inkcre_core.libs.obsrv.failure import Failure, describe_failure
from inkcre_core.business.diagnostics import DiagnosticContext
from inkcre_core.business.ai.contracts import AIRateLimited
from inkcre_core.business.ai.budget import AIQuotaExceeded
from inkcre_core.business.ai.segmentation import Passage, passages
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.persistence.semantic_retrieval.segments import Segment, Target, segment_uow
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.semantic_retrieval import (
  EmbeddingMaintenanceOptions,
  EmbeddingMaintenanceReport,
)
from inkcre_core.persistence.semantic_retrieval.uow import semantic_read_uow

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
  from .main import _ReportBuilder


@dataclass
class _Plan:
  target: Target
  cached: list[Segment] = field(default_factory=list)
  pending: dict[bytes, Passage] = field(default_factory=dict)
  reason: str | None = None
  retry: int | None = None
  failure: Failure | None = None


def _plan(target: Target, limit: int) -> _Plan:
  for resolver in (target.resolver, target.destination):
    if resolver is None:
      continue
    owner = ResolverManager.RESOLVER_CLS.get(resolver)
    if owner is None:
      return _Plan(target, reason="unknown_resolver", retry=3600)
    if not owner.vector_index:
      return _Plan(target, reason="vector_index_disabled")
  if target.label is None or (target.relation is not None and target.other_label is None):
    return _Plan(target, reason="awaiting_projection", retry=300)
  if target.block is not None:
    label = target.label.strip()
    body = target.body or ""
    text = body if not label or body.startswith(label) else label + "\n" + body
  elif (
    target.body
    and target.body.strip()
    and target.label.strip()
    and (target.other_label or "").strip()
  ):
    text = (
      f"subject:\n{target.label}\nproperty:\n{target.body}\nvalue:\n{target.other_label}"
    )
  else:
    text = ""
  if not text.strip():
    return _Plan(target, reason="empty_projection")
  plan = _Plan(target)
  seen: set[bytes] = set()
  cached = set(target.cached)
  for passage in passages(text, limit):
    key = sha256(passage.text.encode()).digest()
    if key in seen:
      continue
    seen.add(key)
    if key in cached:
      plan.cached.append(Segment(key, passage.start, passage.end, None))
    else:
      plan.pending[key] = passage
  return plan


async def maintain_segments(
  profile: EmbeddingProfileModel,
  options: EmbeddingMaintenanceOptions,
  report: "_ReportBuilder",
  *,
  rebuild: bool,
) -> EmbeddingMaintenanceReport:
  profile_id = report.profile
  if rebuild:
    async with segment_uow() as repo:
      await repo.rebuild(profile_id)

  async with semantic_read_uow() as records:
    selected, model, provider = await records.profile_execution_records(profile_id)
  if not selected or not selected.segmented or not provider or not model:
    raise ValueError("Incomplete segmented embedding profile")
  if selected.ai_model != profile.ai_model or selected.dimensions != profile.dimensions:
    raise ValueError("Embedding profile changed during admission")
  byte_limit, batch_limit = AIManager.embedding_limits(provider)
  batch_size = min(options.batch_size, batch_limit or options.batch_size)
  async with segment_uow() as repo:
    targets = await repo.claim(
      profile_id, min(options.scan_page_size, options.max_embeddings)
    )
  plans = [_plan(target, byte_limit or 2048) for target in targets]
  remaining = options.max_embeddings
  while remaining:
    batch: list[tuple[_Plan, bytes, Passage]] = []
    for plan in plans:
      if plan.reason or not plan.pending:
        continue
      if plan.target.retry and batch:
        break
      size = min(remaining, batch_size) - len(batch)
      for key, passage in islice(plan.pending.items(), size):
        batch.append((plan, key, passage))
      if plan.target.retry or len(batch) == min(remaining, batch_size):
        break
    if not batch:
      break
    async with segment_uow() as repo:
      active = await repo.current(
        [p.target.attempt for p, _, _ in batch], selected.ai_model, selected.dimensions
      )
    for plan, _, _ in batch:
      if plan.target.attempt not in active:
        plan.reason, plan.retry = "superseded", 0
    batch = [(p, k, s) for p, k, s in batch if not p.reason]
    if not batch:
      continue
    remaining -= len(batch)
    try:
      vectors = await AIManager.embed(
        selected.ai_model,
        [s.text for _, _, s in batch],
        selected.dimensions,
        records=(model, provider),
      )
    except (AIQuotaExceeded, AIRateLimited) as error:
      failure = describe_failure(error)
      for plan in plans:
        if plan.pending and not plan.reason:
          plan.failure = failure
          if isinstance(error, AIRateLimited):
            plan.reason, plan.retry = "rate_limited", error.retry_after
          else:
            plan.reason, plan.retry = "budget", 3600
      break
    except Exception as error:
      failure = describe_failure(error)
      logger.warning(
        "Embedding batch failed (profile=%s, inputs=%s, error=%s, category=%s, status=%s)",
        profile_id,
        len(batch),
        failure.error_type,
        failure.category,
        failure.status,
      )
      # No inline resends on an uncertain receipt. Next attempt isolates each
      # affected target, so one bad input cannot strand a whole batch.
      for plan, _, _ in batch:
        plan.failure = failure
        plan.reason, plan.retry = "failed", 300 if not plan.target.retry else 3600
      continue
    for (plan, key, part), vector in zip(batch, vectors, strict=True):
      plan.cached.append(Segment(key, part.start, part.end, vector))
      del plan.pending[key]

  async with segment_uow() as repo:
    for plan in sorted(plans, key=lambda p: p.target.id):
      target = plan.target
      if plan.pending and not plan.reason:
        plan.reason, plan.retry = "partial", 0
      if not await repo.finish(target, plan.cached, plan.reason, plan.retry):
        continue
      if plan.reason is None:
        report.embedded += 1
      elif plan.reason not in ("partial", "superseded"):
        identity = target.block if target.block is not None else target.relation
        assert identity is not None
        report.record(
          "block" if target.block is not None else "relation",
          identity,
          "failed" if plan.reason == "failed" else "unavailable",
          plan.reason,
          DiagnosticContext(
            "semantic.embed" if plan.failure else "semantic.project",
            plan.failure,
            plan.retry,
          ),
        )
  return report.build()
