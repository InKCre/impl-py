from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from inkcre_core.business.info_base.labels import read_labels
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.retrieval import (
  EntityType,
  ProjectionOutcome,
  PropagationReason,
  Reason,
  RetrievalItem,
  RetrievalResult,
)


class ProjectionUnavailable(Exception):
  """This entity cannot be indexed with the currently available resolver or data."""


@dataclass
class ProjectionIssues[Key]:
  """Count every skipped projection, retaining only the first diagnostics in scan order."""

  limit: int
  unavailable: int = 0
  failed: int = 0
  samples: list[tuple[Key, ProjectionOutcome, str]] = field(default_factory=list)

  def record(self, key: Key, outcome: ProjectionOutcome, reason: str) -> None:
    if outcome == "unavailable":
      self.unavailable += 1
    else:
      self.failed += 1
    if len(self.samples) < self.limit:
      self.samples.append((key, outcome, reason))


def split_ref(ref: str) -> tuple[EntityType, int]:
  kind, _, identity = ref.partition(":")
  return ("block" if kind == "block" else "relation"), int(identity)


async def fill_labels(
  items: list[RetrievalItem],
  blocks: dict[int, BlockModel],
  cache: dict[int, str] | None = None,
) -> None:
  """Preserve supplied evidence and look up missing local titles once per page."""
  if cache is None:
    cache = {}
  pending: dict[int, BlockModel] = {}
  unlabeled: list[tuple[RetrievalItem, int]] = []
  for item in items:
    if item.label is not None:
      continue
    kind, identity = split_ref(item.entity)
    if kind == "block" and identity in blocks:
      unlabeled.append((item, identity))
      if identity not in cache:
        pending[identity] = blocks[identity]
  if pending:
    cache.update(await read_labels(pending.values()))
  for item, identity in unlabeled:
    item.label = cache.setdefault(identity, item.entity) or item.entity


def ranked(items: Iterable[RetrievalItem]) -> list[RetrievalItem]:
  return sorted(items, key=lambda item: (-item.score, *split_ref(item.entity)))


def completed(items: list[RetrievalItem], limit: int, offset: int = 0) -> RetrievalResult:
  page = items[offset : offset + limit]
  return RetrievalResult(status="found" if page else "not_found", items=page)


def fuse(
  inputs: Sequence[Sequence[RetrievalItem]],
  k: float,
  weights: Sequence[float],
) -> list[RetrievalItem]:
  merged: dict[str, RetrievalItem] = {}
  for items, weight in zip(inputs, weights, strict=True):
    for rank, item in enumerate(items, 1):
      combined = merged.get(item.entity)
      contribution = weight / (k + rank)
      if combined is None:
        combined = item.model_copy(update={"score": 0.0, "reasons": []})
        merged[item.entity] = combined
      combined.score += contribution
      if combined.label is None:
        combined.label = item.label
      for reason in item.reasons:
        if reason not in combined.reasons:
          combined.reasons.append(reason)
  for item in merged.values():
    item.reasons = ordered_reasons(item.reasons)
  return ranked(merged.values())


def ordered_reasons(reasons: list[Reason]) -> list[Reason]:
  seeds = [reason for reason in reasons if reason.kind == "seed"]
  features = [reason for reason in reasons if reason.kind == "feature"]
  propagation = sorted(
    (reason for reason in reasons if reason.kind == "propagation"),
    key=_propagation_order,
  )
  structure = [reason for reason in reasons if reason.kind == "structure"]
  scripted = [reason for reason in reasons if reason.kind == "script"]
  return [*seeds, *features, *scripted, *propagation, *structure]


def _propagation_order(reason: PropagationReason) -> tuple[float, int, tuple[int, ...]]:
  return (
    -reason.contribution,
    len(reason.relations),
    tuple(split_ref(ref)[1] for ref in reason.relations),
  )
