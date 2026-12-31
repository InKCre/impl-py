import typing

import pydantic
from pydantic.json_schema import SkipJsonSchema

POSTGRES_INT_MIN = -(2**31)
POSTGRES_INT_MAX = 2**31 - 1
PostgresInteger = typing.Annotated[
  pydantic.StrictInt, pydantic.Field(ge=POSTGRES_INT_MIN, le=POSTGRES_INT_MAX)
]


def fits_postgres_integer(value: int | None) -> bool:
  return value is not None and POSTGRES_INT_MIN <= value <= POSTGRES_INT_MAX


class ResolverEquality(pydantic.BaseModel, extra="forbid", frozen=True):
  eq: pydantic.StrictStr

  @pydantic.field_validator("eq")
  @classmethod
  def non_empty(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("resolver.eq must be an exact non-empty ID")
    return value


class StorageEquality(pydantic.BaseModel, extra="forbid", frozen=True):
  eq: PostgresInteger


class BlockQueryFilters(pydantic.BaseModel, extra="forbid", frozen=True):
  """Block-only exact AND predicates; omission differs from a null equality."""

  resolver: ResolverEquality | SkipJsonSchema[None] = None
  storage: StorageEquality | SkipJsonSchema[None] = None

  @pydantic.field_validator("resolver", "storage", mode="before")
  @classmethod
  def reject_null_predicate(cls, value):
    if value is None:
      raise ValueError("A supplied predicate must contain eq, not null")
    return value

  @pydantic.model_serializer(mode="wrap")
  def serialize(self, handler: pydantic.SerializerFunctionWrapHandler) -> dict:
    return {key: value for key, value in handler(self).items() if value is not None}

  @property
  def has_conditions(self) -> bool:
    return self.resolver is not None or self.storage is not None
