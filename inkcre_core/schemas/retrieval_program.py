from typing import Annotated, Literal, Self

from pydantic import (
  AfterValidator,
  BaseModel,
  ConfigDict,
  Field,
  StrictBool,
  field_validator,
  model_validator,
)

from pydantic.json_schema import SkipJsonSchema

from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.info_base.query import (
  BlockQueryFilters,
  PostgresInteger,
)

RETRIEVAL_PROGRAM_CAPABILITY = "core.retrieval_program.v1"
RETRIEVAL_CONFIG_KEY = "retrieval"
MAX_RETRIEVAL_REASONS = 8

type EntityType = Literal["block", "relation"]
type FeatureName = Literal["lexical", "semantic"]
type StepStatus = Literal["found", "not_found", "limit_reached", "failed"]
type DecisionStatus = Literal["rules", "model", "rules_fallback"]


def _entity_ref(value: str) -> str:
  kind, _, text = value.partition(":")
  identity = int(text)
  if kind not in ("block", "relation") or text != str(identity):
    raise ValueError("Expected a canonical block:<id> or relation:<id>")
  if not 0 < identity < 2**31:
    raise ValueError("Entity ID is out of range")
  return value


def _nonblank(value: str) -> str:
  if not value.strip():
    raise ValueError("Must not be blank")
  return value


Nonblank = Annotated[str, AfterValidator(_nonblank)]
QueryText = Annotated[str, AfterValidator(lambda value: _nonblank(value.strip()))]
EntityRef = Annotated[
  str,
  Field(pattern=r"^(block|relation):[1-9][0-9]{0,9}$"),
  AfterValidator(_entity_ref),
]
TopK = Annotated[int, Field(strict=True, ge=1, le=100)]
ProfileID = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Nonnegative = Annotated[FiniteNumber, Field(ge=0)]
FuseWeight = Annotated[FiniteNumber, Field(ge=0, le=100)]
RelationWeight = Annotated[FiniteNumber, Field(ge=-100, le=100)]


def _supplied_value(value: object) -> object:
  if value is None:
    raise ValueError("Omit the field or provide a value of the required type")
  return value


class _ContractModel(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True, validate_by_alias=True)


class RetrievalConfig(_ContractModel):
  decision_model: Annotated[str, Field(pattern=r"^([1-9][0-9]{0,18})?$")] = ""

  @field_validator("decision_model")
  @classmethod
  def valid_model_id(cls, value: str) -> str:
    if value and int(value) > 2**63 - 1:
      raise ValueError("AI model ID is out of range")
    return value


class FeatureQuery(_ContractModel):
  query: QueryText
  features: tuple[FeatureName, ...] = Field(min_length=1, max_length=2)
  limit: int = Field(default=20, strict=True, ge=1, le=50)
  filters: BlockQueryFilters | SkipJsonSchema[None] = None
  profile: ProfileID | SkipJsonSchema[None] = None

  _require_values = field_validator("filters", "profile", mode="before")(_supplied_value)

  @field_validator("features")
  @classmethod
  def unique_features(cls, value: tuple[FeatureName, ...]) -> tuple[FeatureName, ...]:
    if len(set(value)) != len(value):
      raise ValueError("Features must be unique")
    return value


class SeedStep(_ContractModel):
  id: Nonblank
  op: Literal["seed"]
  entities: tuple[EntityRef, ...] = Field(min_length=1, max_length=100)


class FeatureStep(FeatureQuery):
  id: Nonblank
  op: Literal["feature"]


class _GraphStep(_ContractModel):
  id: Nonblank
  source: Nonblank = Field(alias="from")
  seeds_limit: int = Field(default=5, strict=True, ge=1, le=20)
  direction: GraphDirection = "both"
  relation_contents: tuple[str, ...] | SkipJsonSchema[None] = None
  limit: TopK = 20
  max_edges: int = Field(default=2000, strict=True, ge=1, le=10000)

  _require_contents = field_validator("relation_contents", mode="before")(_supplied_value)


class PropagateStep(_GraphStep):
  op: Literal["propagate"]
  depth: int = Field(default=2, strict=True, ge=1, le=3)
  decay: float = Field(default=0.5, strict=True, gt=0, le=1)
  relation_weights: dict[str, RelationWeight] = Field(default_factory=dict)
  include_seeds: StrictBool = False
  max_expansions: int = Field(default=200, strict=True, ge=1, le=1000)
  min_activation: Nonnegative = 1e-6
  query: QueryText | SkipJsonSchema[None] = None
  similarity: StrictBool = False
  profile: ProfileID | SkipJsonSchema[None] = None
  decision: Literal["rules", "model"] = "rules"
  max_model_calls: int = Field(default=8, strict=True, ge=1, le=32)

  _require_model_inputs = field_validator("query", "profile", mode="before")(
    _supplied_value
  )

  @model_validator(mode="after")
  def query_required(self) -> Self:
    if (self.similarity or self.decision == "model") and self.query is None:
      raise ValueError("Similarity and model decisions require a query")
    return self


class ExpandStep(_GraphStep):
  op: Literal["expand"]


class FuseStep(_ContractModel):
  id: Nonblank
  op: Literal["fuse"]
  inputs: tuple[Nonblank, ...] = Field(min_length=1, max_length=8)
  k: Annotated[FiniteNumber, Field(ge=0, le=1000)] = 60
  weights: (
    Annotated[tuple[FuseWeight, ...], Field(min_length=1, max_length=8)]
    | SkipJsonSchema[None]
  ) = None
  limit: TopK = 20

  _require_weights = field_validator("weights", mode="before")(_supplied_value)

  @model_validator(mode="after")
  def weights_match_inputs(self) -> Self:
    if self.weights is not None and len(self.weights) != len(self.inputs):
      raise ValueError("Provide exactly one weight per input")
    return self


class FilterStep(_ContractModel):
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
  )(_supplied_value)


type Step = Annotated[
  SeedStep | FeatureStep | PropagateStep | ExpandStep | FuseStep | FilterStep,
  Field(discriminator="op"),
]


class RetrievalProgram(_ContractModel):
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


class RetrievalProgramRequest(_ContractModel):
  program: RetrievalProgram


class SeedReason(BaseModel):
  kind: Literal["seed"] = "seed"
  rank: int


class LexicalReasonEvidence(BaseModel):
  kind: str
  entity: EntityRef


class FeatureReason(BaseModel):
  kind: Literal["feature"] = "feature"
  feature: FeatureName
  rank: int
  score: float | None = None
  profile: int | None = None
  excerpt: str | None = None
  evidence: LexicalReasonEvidence | None = None


class PropagationReason(BaseModel):
  kind: Literal["propagation"] = "propagation"
  seed: EntityRef
  blocks: tuple[EntityRef, ...]
  relations: tuple[EntityRef, ...]
  contribution: float


class StructureReason(BaseModel):
  kind: Literal["structure"] = "structure"
  source: EntityRef = Field(serialization_alias="from")
  relation: EntityRef
  direction: Literal["in", "out"]


type Reason = Annotated[
  SeedReason | FeatureReason | PropagationReason | StructureReason,
  Field(discriminator="kind"),
]


class RetrievalItem(BaseModel):
  entity: EntityRef
  score: float
  reasons: list[Reason] = Field(max_length=MAX_RETRIEVAL_REASONS)
  label: str | None = None


class FeatureError(BaseModel):
  feature: FeatureName
  code: Literal["unavailable", "failed"]
  message: str


class _StepDiagnostics(BaseModel):
  status: StepStatus
  errors: list[FeatureError] | None = None
  decision: DecisionStatus | None = None
  deterministic: bool | None = None
  model_calls: int | None = None
  similarity_missing: int | None = None


class StepResult(_StepDiagnostics):
  items: list[RetrievalItem]


class StepSummary(_StepDiagnostics):
  id: str
  op: str
  count: int


class RetrievalProgramResult(BaseModel):
  status: StepStatus
  deterministic: bool
  items: list[RetrievalItem]
  steps: list[StepSummary]
