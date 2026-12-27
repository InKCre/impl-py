from typing import Annotated

from pydantic import AfterValidator, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE, RankedRequest
from inkcre_core.schemas.retrieval import (
  FeatureName,
  _nonblank,
  ProfileID,
  require_supplied_value,
)


RRF_K = 60


def _strip_query(value: str) -> str:
  return value.strip()


QueryText = Annotated[str, AfterValidator(_strip_query), AfterValidator(_nonblank)]
Features = Annotated[tuple[FeatureName, ...], Field(min_length=1, max_length=2)]
PageSize = Annotated[int, Field(strict=True, ge=1, le=SEARCH_PAGE_SIZE)]


class FeatureQuery(RankedRequest):
  query: QueryText
  features: Features
  limit: PageSize = 20
  matches_limit: PageSize = 8
  evidence_for: (
    Annotated[int, Field(strict=True, gt=0, lt=2**31)] | SkipJsonSchema[None]
  ) = None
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
  def _validate_evidence(self):
    if self.evidence_for is not None and (
      self.features != ("lexical",) or (self.filters and self.filters.has_conditions)
    ):
      raise ValueError("Evidence lookup requires an unfiltered lexical query")
    return self
