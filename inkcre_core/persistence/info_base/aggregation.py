from fractions import Fraction

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlmodel import col

from inkcre_core.schemas.info_base.aggregation import (
  AggregateField,
  AggregateFilter,
  RelationAggregate,
  RelationAggregateQuery,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

from .filters import safe_jsonb


def _matched_rows(query: RelationAggregateQuery):
  blocks = {"root": aliased(BlockModel)}

  def field(selector: AggregateField):
    block = blocks[selector.alias]
    if selector.key is None:
      return col(block.id)
    payload = safe_jsonb(block.content)
    value = sa.func.jsonb_extract_path(payload, selector.key)
    return sa.case(
      (
        sa.and_(
          col(block.storage).is_(None),
          sa.func.jsonb_typeof(value).in_(("string", "number", "boolean")),
        ),
        sa.func.jsonb_extract_path_text(payload, selector.key),
      )
    ).collate("C")

  root = blocks["root"]
  statement = sa.select().select_from(root)
  for edge in query.edges:
    relation = aliased(RelationModel)
    target = blocks[edge.name] = aliased(BlockModel)
    near, far = (
      (col(relation.from_block_id), col(relation.to_block_id))
      if edge.direction == "out"
      else (col(relation.to_block_id), col(relation.from_block_id))
    )
    statement = statement.join(
      relation,
      sa.and_(near == col(blocks[edge.source].id), col(relation.content) == edge.content),
    ).join(target, col(target.id) == far)

  for name, resolver in query.resolvers:
    statement = statement.where(col(blocks[name].resolver) == resolver)

  def predicate(condition: AggregateFilter):
    column = field(condition.field)
    match condition.operator:
      case "eq":
        return column == condition.value
      case "gte":
        return column >= condition.value
      case "lte":
        return column <= condition.value

  statement = statement.where(*(predicate(condition) for condition in query.filters))
  if query.filter_groups:
    statement = statement.where(
      sa.or_(
        *(
          sa.and_(*(predicate(condition) for condition in group))
          for group in query.filter_groups
        )
      )
    )

  key = sa.type_coerce(
    sa.func.jsonb_build_array(*(field(selector) for selector in query.group_by)), JSONB
  )
  if query.sum_field is None:
    return statement.add_columns(key.label("key"))
  return statement.add_columns(key.label("key"), field(query.sum_field).label("value"))


def _sum_by_denominator(rows):
  value = rows.c.value
  slash = sa.func.strpos(value, "/") > 0
  numerator = sa.func.split_part(value, "/", 1)
  denominator = sa.func.split_part(value, "/", 2)
  # Only valid shapes reach numeric casts. A missing or invalid value is counted
  # separately so the caller cannot mistake a partial sum for a complete one.
  number = sa.case(
    (value.op("~")(r"^[+-]?[0-9]+(\.[0-9]+)?$"), sa.cast(value, sa.Numeric)),
    (value.op("~")(r"^[+-]?[0-9]+/0*[1-9][0-9]*$"), sa.cast(numerator, sa.Numeric)),
  )
  divisor = sa.case(
    (slash & denominator.op("~")(r"^0*[1-9][0-9]*$"), sa.cast(denominator, sa.Numeric)),
    else_=sa.literal(1, type_=sa.Numeric),
  )
  return (
    sa.select(
      rows.c.key,
      divisor.label("denominator"),
      sa.func.coalesce(sa.func.sum(number), sa.cast(0, sa.Numeric)).label("numerator"),
      sa.func.count().label("count"),
      (sa.func.count() - sa.func.count(number)).label("invalid"),
    )
    .group_by(rows.c.key, divisor)
    .subquery()
  )


def relation_aggregate_statement(query: RelationAggregateQuery):
  rows = _matched_rows(query).subquery()
  if query.sum_field is None:
    return sa.select(rows.c.key, sa.func.count().label("count")).group_by(rows.c.key)

  partial = _sum_by_denominator(rows)
  ordered = sa.select(
    *partial.c,
    sa.func.row_number()
    .over(partition_by=partial.c.key, order_by=partial.c.denominator)
    .label("step"),
    sa.func.count().over(partition_by=partial.c.key).label("steps"),
  ).cte("denominator_totals")

  # Cross-multiply using the least common denominator. div() divides integer
  # factors exactly. Decimal numerators retain their scale and need no division.
  total = (
    sa.select(*ordered.c).where(ordered.c.step == 1).cte("exact_total", recursive=True)
  )
  common = sa.func.gcd(total.c.denominator, ordered.c.denominator)
  left_factor = sa.func.div(ordered.c.denominator, common)
  right_factor = sa.func.div(total.c.denominator, common)
  total = total.union_all(
    sa.select(
      ordered.c.key,
      total.c.denominator * left_factor,
      total.c.numerator * left_factor + ordered.c.numerator * right_factor,
      total.c.count + ordered.c.count,
      total.c.invalid + ordered.c.invalid,
      ordered.c.step,
      ordered.c.steps,
    )
    .join_from(
      total,
      ordered,
      sa.and_(total.c.key == ordered.c.key, total.c.step + 1 == ordered.c.step),
    )
    .where(total.c.step < total.c.steps)
  )
  return sa.select(
    total.c.key, total.c.count, total.c.numerator, total.c.denominator, total.c.invalid
  ).where(total.c.step == total.c.steps)


async def aggregate_relations(
  session: AsyncSession, query: RelationAggregateQuery
) -> tuple[RelationAggregate, ...]:
  rows = (await session.execute(relation_aggregate_statement(query))).all()
  if query.sum_field is None:
    return tuple(RelationAggregate(tuple(key), count, None) for key, count in rows)
  if any(row.invalid for row in rows):
    raise ValueError("sum field must contain an exact number in every matched row")
  return tuple(
    RelationAggregate(tuple(key), count, Fraction(numerator) / int(denominator))
    for key, count, numerator, denominator, _ in rows
  )
