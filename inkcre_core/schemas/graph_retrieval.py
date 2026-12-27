from typing import Annotated

from pydantic import Field, StrictBool, field_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.retrieval import (
  FiniteNumber,
  Nonnegative,
  RetrievalContract,
  TopK,
  require_supplied_value,
)

RelationWeight = Annotated[FiniteNumber, Field(ge=-100, le=100)]


class ExpansionOptions(RetrievalContract):
  direction: GraphDirection = "both"
  relation_contents: tuple[str, ...] | SkipJsonSchema[None] = None
  limit: TopK = 20
  offset: int = Field(default=0, strict=True, ge=0)
  max_edges: int = Field(default=2000, strict=True, ge=1, le=10000)

  _require_contents = field_validator("relation_contents", mode="before")(
    require_supplied_value
  )


class PropagationOptions(ExpansionOptions):
  depth: int = Field(default=2, strict=True, ge=1, le=3)
  decay: float = Field(default=0.5, strict=True, gt=0, le=1)
  relation_weights: dict[str, RelationWeight] = Field(default_factory=dict)
  include_seeds: StrictBool = False
  max_expansions: int = Field(default=200, strict=True, ge=1, le=1000)
  min_activation: Nonnegative = 1e-6
