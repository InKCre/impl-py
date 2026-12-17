from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.feature_retrieval import FeatureQuery, QueryText
from inkcre_core.schemas.graph_retrieval import ExpansionOptions, PropagationOptions
from inkcre_core.schemas.info_base.query import PostgresInteger
from inkcre_core.schemas.retrieval import (
  EntityRef,
  EntityType,
  FeatureError,
  FiniteNumber,
  Nonblank,
  ProfileID,
  RetrievalContract,
  RetrievalItem,
  StepStatus,
  TopK,
  require_supplied_value,
)
from inkcre_core.business.graph_retrieval.semantic import DecisionStatus

RETRIEVAL_PROGRAM_CAPABILITY = "core.retrieval_program.v1"
FuseWeight = Annotated[FiniteNumber, Field(ge=0, le=100)]


class SeedStep(RetrievalContract):
  id: Nonblank
  op: Literal["seed"]
  entities: tuple[EntityRef, ...] = Field(min_length=1, max_length=100)


class FeatureStep(FeatureQuery):
  id: Nonblank
  op: Literal["feature"]


class _GraphInput(RetrievalContract):
  id: Nonblank
  source: Nonblank = Field(alias="from")
  seeds_limit: int = Field(default=5, strict=True, ge=1, le=20)


class PropagateStep(PropagationOptions, _GraphInput):
  op: Literal["propagate"]
  query: QueryText | SkipJsonSchema[None] = None
  similarity: StrictBool = False
  profile: ProfileID | SkipJsonSchema[None] = None
  decision: Literal["rules", "model"] = "rules"

  _require_model_inputs = field_validator("query", "profile", mode="before")(
    require_supplied_value
  )

  @model_validator(mode="after")
  def query_required(self) -> Self:
    if (self.similarity or self.decision == "model") and self.query is None:
      raise ValueError("Similarity and model decisions require a query")
    return self


class ExpandStep(ExpansionOptions, _GraphInput):
  op: Literal["expand"]


class FuseStep(RetrievalContract):
  id: Nonblank
  op: Literal["fuse"]
  inputs: tuple[Nonblank, ...] = Field(min_length=1, max_length=8)
  k: Annotated[FiniteNumber, Field(ge=0, le=1000)] = 60
  weights: (
    Annotated[tuple[FuseWeight, ...], Field(min_length=1, max_length=8)]
    | SkipJsonSchema[None]
  ) = None
  limit: TopK = 20

  _require_weights = field_validator("weights", mode="before")(require_supplied_value)

  @model_validator(mode="after")
  def weights_match_inputs(self) -> Self:
    if self.weights is not None and len(self.weights) != len(self.inputs):
      raise ValueError("Provide exactly one weight per input")
    return self


class FilterStep(RetrievalContract):
  id: Nonblank
  op: Literal["filter"]
  source: Nonblank = Field(alias="from")
  entity_type: EntityType | SkipJsonSchema[None] = None
  resolver: Nonblank | SkipJsonSchema[None] = None
  storage: Annotated[PostgresInteger, Field(ge=1)] | SkipJsonSchema[None] = None
  exclude: tuple[EntityRef, ...] = ()
  exclude_from: tuple[Nonblank, ...] = ()
  limit: TopK = 20

  _require_predicates = field_validator(
    "entity_type", "resolver", "storage", mode="before"
  )(require_supplied_value)


type Step = Annotated[
  SeedStep | FeatureStep | PropagateStep | ExpandStep | FuseStep | FilterStep,
  Field(discriminator="op"),
]


class RetrievalProgram(RetrievalContract):
  version: Annotated[int, Field(strict=True, ge=1, le=1)]
  steps: tuple[Step, ...] = Field(min_length=1, max_length=16)
  output: Nonblank

  @model_validator(mode="after")
  def validate_references(self) -> Self:
    seen: set[str] = set()
    for step in self.steps:
      if step.id in seen:
        raise ValueError(f"Duplicate step ID: {step.id}")
      match step:
        case FuseStep():
          references = step.inputs
        case FilterStep():
          references = (step.source, *step.exclude_from)
        case PropagateStep() | ExpandStep():
          references = (step.source,)
        case _:
          references = ()
      for reference in references:
        if reference not in seen:
          raise ValueError(f"Step {step.id} must reference a preceding step: {reference}")
      seen.add(step.id)
    if self.output not in seen:
      raise ValueError("Output must reference an existing step")
    return self


class RetrievalProgramRequest(RetrievalContract):
  program: RetrievalProgram


class _StepDiagnostics(BaseModel):
  status: StepStatus
  errors: list[FeatureError] | None = None
  decision: DecisionStatus | None = None
  deterministic: bool | None = None
  similarity_missing: int | None = None


class StepSummary(_StepDiagnostics):
  id: str
  op: str
  count: int


class RetrievalProgramResult(BaseModel):
  status: StepStatus
  deterministic: bool
  items: list[RetrievalItem]
  steps: list[StepSummary]
