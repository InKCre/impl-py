from collections.abc import Iterable, Sequence

from inkcre_core.schemas.retrieval import (
  EntityType,
  PropagationReason,
  Reason,
  RetrievalItem,
  RetrievalResult,
)

MAX_GRAPH_REASONS = 8


def split_ref(ref: str) -> tuple[EntityType, int]:
  kind, _, identity = ref.partition(":")
  return ("block" if kind == "block" else "relation"), int(identity)


def ranked(items: Iterable[RetrievalItem]) -> list[RetrievalItem]:
  return sorted(items, key=lambda item: (-item.score, *split_ref(item.entity)))


def completed(items: list[RetrievalItem], limit: int | None = None) -> RetrievalResult:
  return RetrievalResult(status="found" if items else "not_found", items=items[:limit])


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
  return [*seeds, *features, *scripted, *[*propagation, *structure][:MAX_GRAPH_REASONS]]


def _propagation_order(reason: PropagationReason) -> tuple[float, int, tuple[int, ...]]:
  return (
    -reason.contribution,
    len(reason.relations),
    tuple(split_ref(ref)[1] for ref in reason.relations),
  )
