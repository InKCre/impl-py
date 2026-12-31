from operator import itemgetter
from typing import Literal, NamedTuple

import sqlalchemy
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects.postgresql import ARRAY, TSVECTOR
from sqlalchemy.sql.schema import Column, ForeignKeyConstraint, Table
from sqlalchemy.sql.type_api import TypeEngine

from migrations.metadata import get_target_metadata

from .constants import PROTOCOL_SCHEMA


PROTOCOL_DOCUMENT_FORMAT = 1
OCTET_STREAM = "application/octet-stream"
POSTGREST_OCTET_STREAM_TYPE = f'{PROTOCOL_SCHEMA}."{OCTET_STREAM}"'


class _Scalar(NamedTuple):
  postgres: str
  document: dict[str, str]


_TEXT = _Scalar("text", {"kind": "string"})
_UUID = _Scalar("uuid", {"kind": "string", "format": "uuid"})
_INTEGER = _Scalar("integer", {"kind": "number", "format": "integer"})
_JSONB = _Scalar("jsonb", {"kind": "json", "database_type": "jsonb"})
_BYTES = _Scalar("bytea", {"kind": "string", "format": "bytea"})
_STREAM = _Scalar(
  POSTGREST_OCTET_STREAM_TYPE,
  {**_BYTES.document, "database_type": POSTGREST_OCTET_STREAM_TYPE},
)
_TIMESTAMP = _Scalar(
  "timestamp with time zone",
  {"kind": "string", "format": "date-time", "database_type": "timestamp with time zone"},
)


class _Function(NamedTuple):
  arguments: dict[str | None, _Scalar]
  returns: _Scalar
  volatility: Literal["immutable", "stable", "volatile"] = "volatile"
  returns_set: bool = False

  def document(self) -> dict[str, object]:
    result: dict[str, object] = {
      "arguments": [
        {"name": name, "type": kind.document.copy()}
        for name, kind in self.arguments.items()
      ],
      "returns": self.returns.document.copy(),
      "returns_set": self.returns_set,
      "volatility": self.volatility,
    }
    if self.arguments.get(None) == _BYTES:
      result["request_media_type"] = OCTET_STREAM
    if self.returns == _STREAM:
      result["response_media_type"] = OCTET_STREAM
    return result


_FUNCTIONS = {
  "patch_extension_installation": _Function(
    {"p_name": _TEXT, "p_peer_id": _UUID, "p_patch": _JSONB, "p_expected": _JSONB}, _JSONB
  ),
  "create_storage_blob": _Function({None: _BYTES}, _UUID),
  "read_storage_blob": _Function({"blob_id": _UUID}, _STREAM, "stable"),
  "renew_peer_lease": _Function({"peer": _UUID, "ttl_seconds": _INTEGER}, _TIMESTAMP),
}


def _function_documents() -> dict[str, dict[str, object]]:
  return {name: fn.document() for name, fn in _FUNCTIONS.items()}


PROTOCOL_FUNCTIONS = _function_documents()


def protocol_database_function_signatures() -> dict[
  str, tuple[tuple[str, ...], tuple[str, ...], str, bool, str]
]:
  """Compare functions in declaration order using pg_proc's one-letter volatility codes."""
  return {
    name: (
      tuple(arg for arg in fn.arguments if arg is not None),
      tuple(kind.postgres for kind in fn.arguments.values()),
      fn.returns.postgres,
      fn.returns_set,
      fn.volatility[0],
    )
    for name, fn in _FUNCTIONS.items()
  }


_SCALARS = {
  sqlalchemy.JSON: {"kind": "json"},
  sqlalchemy.Uuid: _UUID.document,
  sqlalchemy.DateTime: {"kind": "string", "format": "date-time"},
  sqlalchemy.LargeBinary: _BYTES.document,
  TSVECTOR: {"kind": "string", "format": "tsvector"},
  sqlalchemy.Boolean: {"kind": "boolean"},
  sqlalchemy.Integer: {"kind": "number"},
  sqlalchemy.Numeric: {"kind": "number"},
  sqlalchemy.String: _TEXT.document,
}


def _type_document(column_type: TypeEngine[object]) -> dict[str, object]:
  if isinstance(column_type, sqlalchemy.TypeDecorator):
    return _type_document(column_type.impl_instance)
  if isinstance(column_type, ARRAY):
    return {"kind": "array", "items": _type_document(column_type.item_type)}
  if isinstance(column_type, sqlalchemy.Enum):
    return {"kind": "enum", "values": list(column_type.enums)}
  if isinstance(column_type, VECTOR):
    return {"kind": "array", "items": {"kind": "number"}}
  for kind, document in _SCALARS.items():
    if isinstance(column_type, kind):
      return dict(document)
  raise TypeError(f"unsupported protocol column type: {column_type!r}")


def _column_document(column: Column[object]) -> dict[str, object]:
  generated = column.primary_key and isinstance(column.type, sqlalchemy.Integer)
  return {
    "type": _type_document(column.type),
    "nullable": column.nullable,
    "generated": generated,
    "has_default": (
      generated or column.default is not None or column.server_default is not None
    ),
  }


def _relationship_document(
  table: Table,
  constraint: ForeignKeyConstraint,
) -> dict[str, object]:
  elements = sorted(constraint.elements, key=lambda element: element.parent.name)
  columns = [element.parent.name for element in elements]
  return {
    "foreign_key_name": constraint.name or f"{table.name}_{'_'.join(columns)}_fkey",
    "columns": columns,
    "referenced_relation": constraint.referred_table.name,
    "referenced_columns": [element.column.name for element in elements],
    "one_to_one": False,
  }


def _relation_document(table: Table) -> dict[str, object]:
  relationships = [
    _relationship_document(table, constraint)
    for constraint in table.foreign_key_constraints
  ]
  relationships.sort(key=itemgetter("foreign_key_name", "referenced_relation"))
  return {
    "columns": {
      column.name: _column_document(column)
      for column in sorted(table.columns, key=lambda column: column.name)
    },
    "relationships": relationships,
  }


def protocol_document() -> dict[str, object]:
  """Describe every relation admitted through PostgREST without opening a database."""
  metadata = get_target_metadata()
  relations = {
    table.name: _relation_document(table)
    for table in sorted(metadata.tables.values(), key=lambda table: table.name)
    if table.schema == PROTOCOL_SCHEMA
  }
  return {
    "format": PROTOCOL_DOCUMENT_FORMAT,
    "schema": PROTOCOL_SCHEMA,
    "relations": relations,
    "functions": _function_documents(),
  }
