"""PostgreSQL predicates for columns whose contents must be valid JSON."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

type _JSONColumn = sa.SQLColumnExpression[object] | str


def find_by_json_field(
  column: _JSONColumn, field_name: str, value: str
) -> sa.ColumnElement[bool]:
  return sa.cast(column, JSONB)[field_name].astext == value


def find_by_nested_json(
  column: _JSONColumn, parent: str, child: str, value: str
) -> sa.ColumnElement[bool]:
  return sa.cast(column, JSONB)[(parent, child)].astext == value


def find_by_json_contains(
  column: _JSONColumn, json_obj: dict[str, object]
) -> sa.ColumnElement[bool]:
  return sa.cast(column, JSONB).contains(json_obj)
