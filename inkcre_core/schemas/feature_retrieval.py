from typing import Annotated

from pydantic import Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.pagination import (
  DEFAULT_MATCHES_LIMIT,
  DEFAULT_SEARCH_LIMIT,
  RankedRequest,
  StrictSearchLimit,
)
from inkcre_core.schemas.retrieval import (
  EvidenceTarget,
  FeatureName,
  QueryText as QueryText,
  ProfileID,
  require_supplied_value,
)


RRF_K = 60


FeatureSelection = Annotated[tuple[FeatureName, ...], Field(min_length=1, max_length=2)]


class FeatureQuery(RankedRequest):
  query: QueryText
  features: FeatureSelection
  limit: StrictSearchLimit = DEFAULT_SEARCH_LIMIT
  matches_limit: StrictSearchLimit = DEFAULT_MATCHES_LIMIT
  evidence_for: EvidenceTarget | SkipJsonSchema[None] = None
  filters: BlockQueryFilters | SkipJsonSchema[None] = None
  profile: ProfileID | SkipJsonSchema[None] = None

  _require_values = field_validator("filters", "profile", mode="before")(
    require_supplied_value
  )

  @field_validator("features")
  @classmethod
  def unique_features(cls, value: tuple[FeatureName, ...]) -> tuple[FeatureName, ...]:
    if len(set(value)) != len(value):
      raise ValueError("Features must be unique")
    return value

  @model_validator(mode="after")
  def _validate_local_query(self):
    if self.cursor is not None:
      _ = self.window
    if self.evidence_for is not None and (
      self.features != ("lexical",) or (self.filters and self.filters.has_conditions)
    ):
      raise ValueError("Evidence lookup requires an unfiltered lexical query")
    return self
