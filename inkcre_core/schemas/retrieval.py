from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

type EntityType = Literal["block", "relation"]
ProjectionOutcome = Literal["unavailable", "failed"]
type StepStatus = Literal["found", "not_found", "limit_reached", "failed"]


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
QueryText = Annotated[Nonblank, AfterValidator(str.strip)]
EvidenceTarget = Annotated[int, Field(strict=True, gt=0, lt=2**31)]
EntityRef = Annotated[
  str,
  Field(pattern=r"^(block|relation):[1-9][0-9]{0,9}$"),
  AfterValidator(_entity_ref),
]
TopK = Annotated[int, Field(strict=True, ge=1, le=100)]
ProfileID = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
FiniteNumber = Annotated[float, Field(strict=True, allow_inf_nan=False)]
Nonnegative = Annotated[FiniteNumber, Field(ge=0)]


def require_supplied_value(value: object) -> object:
  if value is None:
    raise ValueError("Omit the field or provide a value of the required type")
  return value


class RetrievalContract(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True, validate_by_alias=True)


type FeatureName = Literal[
  "lexical", "semantic", "exact", "duplicate", "shape", "sound", "words"
]


class SeedReason(BaseModel):
  kind: Literal["seed"] = "seed"
  rank: int


class LexicalReasonEvidence(BaseModel):
  kind: str
  entity: EntityRef
  resolver: str | None = Field(default=None, exclude_if=lambda value: value is None)
  label: str | None = Field(default=None, exclude_if=lambda value: value is None)


class MediaReasonEvidence(BaseModel):
  """The exact sample, its original block and the other locations of the file."""

  kind: str
  entity: EntityRef
  at_ms: int | None = None
  text_block: int | None = None
  copies: list[int]


class FeatureReason(BaseModel):
  kind: Literal["feature"] = "feature"
  feature: FeatureName
  rank: int
  score: float | None = None
  profile: int | None = None
  excerpt: str | None = None
  evidence: MediaReasonEvidence | LexicalReasonEvidence | None = None
  matches_total: int | None = None
  matches_shown: int | None = None
  summary: str | None = None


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


class ScriptReason(BaseModel):
  kind: Literal["script"] = "script"
  summary: str


type Reason = Annotated[
  SeedReason | FeatureReason | PropagationReason | StructureReason | ScriptReason,
  Field(discriminator="kind"),
]


class RetrievalItem(BaseModel):
  entity: EntityRef
  score: float
  reasons: list[Reason]
  label: str | None = None


class FeatureError(BaseModel):
  feature: FeatureName
  code: Literal[
    "unavailable", "failed", "rejected", "budget", "rate_limited", "declined", "pending"
  ]
  message: str
  retry_after: int | None = Field(default=None, exclude_if=lambda value: value is None)


class RetrievalResult(BaseModel):
  status: StepStatus
  budget: Literal["graph_edges", "graph_expansions"] | None = Field(
    default=None, exclude=True
  )
  items: list[RetrievalItem]
