"""Sample only identities. Never infer coverage or cause counts from the sample."""

from dataclasses import dataclass
from typing import Literal, Protocol

from inkcre_core.libs.obsrv.failure import Failure
from inkcre_core.schemas.diagnostics import DiagnosticGroup, DiagnosticStage


class Diagnostic(Protocol):
  @property
  def outcome(self) -> Literal["failed", "unavailable", "no_output"]: ...

  @property
  def reason(self) -> str: ...


@dataclass(frozen=True)
class DiagnosticContext:
  stage: DiagnosticStage
  failure: Failure | None = None
  retry_seconds: int | None = None


class Diagnostics[T: Diagnostic]:
  def __init__(self, limit: int):
    self.limit = limit
    self._groups: dict[DiagnosticGroup, DiagnosticGroup] = {}
    self._examples: list[tuple[int, T]] = []
    self._total = 0

  def add(
    self,
    item: T,
    context: DiagnosticContext,
  ) -> None:
    failure = context.failure
    key = DiagnosticGroup(
      stage=context.stage,
      outcome=item.outcome,
      reason=item.reason,
      count=0,
      error_type=failure.error_type if failure else None,
      category=failure.category if failure else None,
      status=failure.status if failure else None,
      retry_seconds=context.retry_seconds,
    )
    previous = self._groups.get(key)
    bucket = previous or key
    self._groups[key] = bucket.model_copy(
      update={
        "count": bucket.count + 1,
        "sample_request_id": bucket.sample_request_id
        or (failure.request_id if failure else None),
      }
    )
    self._total += 1
    if not self.limit:
      return
    # Keep input order while everything fits. Under pressure retain failures,
    # then actionable deferrals before normal skips. Prefer a new cause within a tier.
    if item.outcome == "failed":
      tier = 0
    elif (
      failure
      or context.retry_seconds
      or item.reason in ("budget", "rate_limited", "declined", "rejected")
    ):
      tier = 1
    else:
      tier = 2
    priority = 2 * tier + int(previous is not None)
    if len(self._examples) == self.limit:
      worst = max(rank for rank, _ in self._examples)
      if priority >= worst:
        return
      i = next(i for i in reversed(range(self.limit)) if self._examples[i][0] == worst)
      self._examples.pop(i)
    self._examples.append((priority, item))

  def count(self, outcome: str) -> int:
    return sum(group.count for group in self.groups if group.outcome == outcome)

  @property
  def examples(self) -> tuple[T, ...]:
    return tuple(item for _, item in self._examples)

  @property
  def groups(self) -> tuple[DiagnosticGroup, ...]:
    return tuple(self._groups.values())

  @property
  def omitted(self) -> int:
    return self._total - len(self._examples)
