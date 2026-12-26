"""PATCH fields may be absent, independently of whether they accept null."""

import typing

import pydantic
from pydantic.experimental.missing_sentinel import MISSING


if typing.TYPE_CHECKING:
  type Omittable[T] = T | MISSING
else:
  # Only an omitted field can be MISSING. Validate submitted values as T so
  # errors point at the field, without a second, impossible sentinel error.
  _T = typing.TypeVar("_T")
  Omittable = typing.Annotated[_T, pydantic.Field(default=MISSING)]
