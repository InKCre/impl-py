from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.semantic_retrieval import VectorRetrievalOptions
from inkcre_core.schemas.media_retrieval import MediaReference
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.pagination import (
  DEFAULT_MATCHES_LIMIT,
  DEFAULT_SEARCH_LIMIT,
  RankedRequest,
  SearchCursor,
  StrictSearchLimit,
)
from inkcre_core.schemas.retrieval import (
  EvidenceTarget,
  FeatureName,
  FeatureError,
  RetrievalResult,
  RetrievalItem,
  QueryText as QueryText,
  ProfileID,
  require_supplied_value,
)


FEATURE_RETRIEVAL_CAPABILITY = "core.feature_retrieval.v1"
RRF_K = 60

MinScore = Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)]
EntityTypes = Annotated[frozenset[Literal["block", "relation"]], Field(min_length=1)]


FeatureSelection = Annotated[tuple[FeatureName, ...], Field(min_length=1, max_length=7)]


class FeatureQuery(RankedRequest):
  model_config = {"hide_input_in_errors": True}
  query: QueryText | SkipJsonSchema[None] = Field(
    default=None, description="Text alone or accompanying the reference"
  )
  reference: MediaReference | SkipJsonSchema[None] = None
  target: Literal["media", "block"] | SkipJsonSchema[None] = Field(
    default=None,
    description="Use block for lexical hits or media for text-to-image queries.",
  )
  features: FeatureSelection
  min_score: MinScore | SkipJsonSchema[None] = Field(
    default=None,
    description="Minimum cosine score for the semantic feature, before fusion.",
  )
  entity_types: EntityTypes | SkipJsonSchema[None] = None
  limit: StrictSearchLimit = DEFAULT_SEARCH_LIMIT
  matches_limit: StrictSearchLimit = DEFAULT_MATCHES_LIMIT
  evidence_for: EvidenceTarget | SkipJsonSchema[None] = None
  filters: BlockQueryFilters | SkipJsonSchema[None] = None
  profile: ProfileID | SkipJsonSchema[None] = None

  _require_values = field_validator(
    "query",
    "reference",
    "target",
    "filters",
    "profile",
    "min_score",
    "entity_types",
    mode="before",
  )(require_supplied_value)

  @field_validator("features")
  @classmethod
  def unique_features(cls, value: tuple[FeatureName, ...]) -> tuple[FeatureName, ...]:
    if len(set(value)) != len(value):
      raise ValueError("Features must be unique")
    return value

  def _ranking(self) -> tuple[int, dict]:
    limit, conditions = super()._ranking()
    if self.entity_types:
      conditions["entity_types"] = sorted(self.entity_types)
    return limit, conditions

  @property
  def text(self) -> str:
    assert self.query is not None
    return self.query

  @property
  def uses_media(self) -> bool:
    return bool(
      self.reference
      or self.target == "media"
      or set(self.features) - {"lexical", "semantic"}
    )

  @model_validator(mode="after")
  def _validate_local_query(self):
    features = set(self.features)
    ref = self.reference
    if not self.query and (not ref or features & {"lexical", "words"}):
      raise ValueError("Supply query text for lexical and words, or a reference for media")
    if self.profile is not None and features == {"lexical"}:
      raise ValueError("A profile requires semantic or media features")
    if (
      self.min_score is not None or self.entity_types is not None
    ) and "semantic" not in features:
      raise ValueError("min_score and entity_types apply to semantic features")
    if self.target == "block" and (
      features != {"lexical"} or self.evidence_for is not None
    ):
      raise ValueError(
        "Individual Block lookup requires lexical alone without evidence_for"
      )
    if self.uses_media:
      if self.entity_types and "block" not in self.entity_types:
        raise ValueError("Media matches require block entities")
      if not features - {"lexical", "words"} and ref:
        raise ValueError("Choose a feature that uses the reference")
      if self.target and features == {"lexical"}:
        raise ValueError("Use words to search media text")
      if self.query and not features & {"lexical", "words", "semantic"}:
        raise ValueError("No selected feature uses text")
      if self.query and len(self.query) > 4096:
        raise ValueError("Media query exceeds 4096 characters")
      if features & {"exact", "duplicate", "shape", "sound"} and not ref:
        raise ValueError("Missing media reference")
      if ref and (
        ("exact" in features and ref.region)
        or ("sound" in features and (ref.image_base64 or ref.region))
        or (ref.audio_base64 and features & {"shape", "duplicate", "semantic"})
      ):
        raise ValueError("Incompatible reference and features")
    if self.evidence_for is not None and (
      self.features != ("lexical",) or (self.filters and self.filters.has_conditions)
    ):
      raise ValueError("Evidence lookup requires an unfiltered lexical query")
    return self

  def vector_options(self) -> VectorRetrievalOptions:
    return VectorRetrievalOptions(
      limit=self.limit,
      filters=self.filters,
      min_score=self.min_score,
      entity_types=self.entity_types or frozenset(("block", "relation")),
    )


class FeatureResult(RetrievalResult):
  errors: list[FeatureError] | None = None
  next_cursor: SearchCursor | None = None
  selected_profile: ProfileID | None = Field(exclude=True, default=None)
  empty_lexical: bool = Field(exclude=True, default=False)

  @classmethod
  def page(
    cls,
    items: list[RetrievalItem],
    cursor: str | None,
    *,
    selected_profile: ProfileID | None = None,
    empty_lexical: bool = False,
  ):
    return cls(
      items=items,
      status="found" if items else "not_found",
      next_cursor=cursor,
      selected_profile=selected_profile,
      empty_lexical=empty_lexical,
    )
