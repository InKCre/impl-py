from typing import Annotated

from pydantic import AfterValidator, Field, field_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.retrieval import (
  FeatureName,
  _nonblank,
  ProfileID,
  RetrievalContract,
  require_supplied_value,
)


def _strip_query(value: str) -> str:
  return value.strip()


QueryText = Annotated[str, AfterValidator(_strip_query), AfterValidator(_nonblank)]


class FeatureQuery(RetrievalContract):
  query: QueryText
  features: tuple[FeatureName, ...] = Field(min_length=1, max_length=2)
  limit: int = Field(default=20, strict=True, ge=1, le=50)
  matches_limit: int = Field(default=8, strict=True, ge=1, le=50)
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
