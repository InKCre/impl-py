"""Exact aggregation over directed InfoBase paths."""

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal


@dataclass(frozen=True)
class AggregateEdge:
  """Bind a new alias by following one relation from an already bound block."""

  name: str
  content: str
  direction: Literal["out", "in"]
  source: str = "root"


@dataclass(frozen=True)
class AggregateField:
  """Select a block ID, or the text of a top-level inline JSON scalar.

  With no key this selects the ID. Missing keys, nulls, non-scalars, file-backed
  content and invalid JSON have a null value.
  """

  alias: str = "root"
  key: str | None = None


@dataclass(frozen=True)
class AggregateFilter:
  """Compare an ID numerically or JSON scalar text lexically."""

  field: AggregateField
  operator: Literal["eq", "lte", "gte"]
  value: int | str


@dataclass(frozen=True)
class RelationAggregateQuery:
  """Count joined rows and optionally sum one exact numeric field.

  Joins are inner joins, with one row per matching combination of edges.
  Every filter must match. When filter_groups are supplied, all filters in at
  least one group must also match.
  Group keys follow group_by order. Matched rows must all carry a valid sum field
  when requested. Decimal and numerator/positive-denominator forms are accepted.
  """

  edges: tuple[AggregateEdge, ...]
  resolvers: tuple[tuple[str, str], ...] = ()
  filters: tuple[AggregateFilter, ...] = ()
  group_by: tuple[AggregateField, ...] = ()
  sum_field: AggregateField | None = None
  filter_groups: tuple[tuple[AggregateFilter, ...], ...] = ()

  def __post_init__(self) -> None:
    aliases = {"root"}
    if not self.edges:
      raise ValueError("at least one relation is required")
    for edge in self.edges:
      if not edge.name or edge.name in aliases or edge.source not in aliases:
        raise ValueError("each edge must bind a new alias from an existing alias")
      if edge.direction not in ("out", "in"):
        raise ValueError("edge direction must be out or in")
      aliases.add(edge.name)
    if any(not group for group in self.filter_groups):
      raise ValueError("aggregate filter groups must not be empty")
    conditions = (*self.filters, *(item for group in self.filter_groups for item in group))
    fields = (*self.group_by, *(item.field for item in conditions))
    if self.sum_field is not None:
      if self.sum_field.key is None:
        raise ValueError("sum_field must select an inline JSON field")
      fields += (self.sum_field,)
    used_aliases = {field.alias for field in fields} | {
      alias for alias, _ in self.resolvers
    }
    if used_aliases - aliases:
      raise ValueError("unknown block alias")
    for item in conditions:
      expected = int if item.field.key is None else str
      if type(item.value) is not expected or item.operator not in ("eq", "lte", "gte"):
        raise ValueError("invalid comparison for aggregate field")


@dataclass(frozen=True)
class RelationAggregate:
  key: tuple[int | str | None, ...]
  count: int
  total: Fraction | None
