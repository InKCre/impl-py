import typing

import pydantic
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.feature_retrieval import FeatureQuery, FeatureSelection
from inkcre_core.schemas.retrieval import (
  EvidenceTarget,
  ProfileID,
  QueryText,
  require_supplied_value,
)
from inkcre_core.schemas.pagination import (
  DEFAULT_MATCHES_LIMIT,
  DEFAULT_SEARCH_LIMIT,
  SearchCursor,
  StrictSearchLimit,
)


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
  profile: ProfileID | SkipJsonSchema[None] = None
  features: FeatureSelection | SkipJsonSchema[None] = None
  filters: BlockQueryFilters | SkipJsonSchema[None] = None
  limit: StrictSearchLimit = DEFAULT_SEARCH_LIMIT
  matches_limit: StrictSearchLimit = DEFAULT_MATCHES_LIMIT
  evidence_for: EvidenceTarget | SkipJsonSchema[None] = None
  cursor: typing.Annotated[str, pydantic.Field(max_length=16384)] | SkipJsonSchema[None] = (
    None
  )
  source_scopes: tuple[LexicalSourceScope, ...] = pydantic.Field(default=(), max_length=4)
  include_info_base: pydantic.StrictBool = True
  labels_only: pydantic.StrictBool = False

  _require_values = pydantic.field_validator(
    "query", "features", "profile", "filters", "cursor", "evidence_for", mode="before"
  )(require_supplied_value)

  def feature_query(self) -> FeatureQuery:
    return FeatureQuery.model_validate(
      self.model_dump(include=set(FeatureQuery.model_fields), exclude_none=True)
    )
