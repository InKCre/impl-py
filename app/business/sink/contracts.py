import typing

import pydantic
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.feature_retrieval import QueryText
from inkcre_core.schemas.retrieval import FeatureName
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE, SearchCursor


ContentMode: typing.TypeAlias = typing.Literal["raw", "hydrated", "solved"]


class ResolverMethodCall(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  method: str
  arguments: dict[str, object] = pydantic.Field(default_factory=dict)


class LexicalSourceScope(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: pydantic.StrictInt
  cursor: SearchCursor | None = None
  options: dict[str, object] = pydantic.Field(default_factory=dict)


class QueryArguments(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  query: QueryText | SkipJsonSchema[None] = None
  features: (
    typing.Annotated[tuple[FeatureName, ...], pydantic.Field(min_length=1, max_length=2)]
    | SkipJsonSchema[None]
  ) = None
  filters: BlockQueryFilters | SkipJsonSchema[None] = None
  limit: typing.Annotated[pydantic.StrictInt, pydantic.Field(ge=1, le=SEARCH_PAGE_SIZE)] = (
    20
  )
  matches_limit: typing.Annotated[
    pydantic.StrictInt, pydantic.Field(ge=1, le=SEARCH_PAGE_SIZE)
  ] = 8
  evidence_for: (
    typing.Annotated[pydantic.StrictInt, pydantic.Field(ge=1, lt=2**31)]
    | SkipJsonSchema[None]
  ) = None
  cursor: typing.Annotated[str, pydantic.Field(max_length=16384)] | SkipJsonSchema[None] = (
    None
  )
  source_scopes: tuple[LexicalSourceScope, ...] = pydantic.Field(default=(), max_length=4)
  include_info_base: pydantic.StrictBool = True
  labels_only: pydantic.StrictBool = False

  @pydantic.field_validator(
    "query", "features", "filters", "cursor", "evidence_for", mode="before"
  )
  @classmethod
  def reject_null(cls, value: object) -> object:
    if value is None:
      raise ValueError("Omit the field or provide a value of the required type")
    return value
