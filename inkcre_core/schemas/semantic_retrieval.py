import math
import typing
from dataclasses import dataclass
from inkcre_core.schemas.info_base.main import Vector

import pydantic

from inkcre_core.database_contract.jobs import (
  EmbeddingMaintenanceOptions as EmbeddingMaintenanceOptions,
  EmbeddingMaintenanceJobParameters as EmbeddingMaintenanceJobParameters,
)
from inkcre_core.schemas.ai import EmbeddingProfileID
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.retrieval import Nonblank
from inkcre_core.schemas.pagination import (
  DEFAULT_SEARCH_LIMIT,
  RankedRequest,
  SearchCursor,
  SearchLimit,
)


SemanticEntityType: typing.TypeAlias = typing.Literal["block", "relation"]


def _default_entity_types() -> frozenset[SemanticEntityType]:
  return frozenset(("block", "relation"))


class SemanticRetrievalConfig(pydantic.BaseModel):
  """Deployment-owned selection of the default vector space."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  default_profile: EmbeddingProfileID | None = None


class VectorRetrievalOptions(pydantic.BaseModel):
  """Query-scoped controls over one already compatible vector space."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  limit: SearchLimit = DEFAULT_SEARCH_LIMIT
  min_score: float | None = pydantic.Field(default=None, ge=-1, le=1)
  filters: BlockQueryFilters | None = None
  entity_types: frozenset[SemanticEntityType] = pydantic.Field(
    default_factory=_default_entity_types,
    min_length=1,
  )

  @pydantic.field_validator("min_score")
  @classmethod
  def finite_min_score(cls, value: float | None) -> float | None:
    if value is not None and not math.isfinite(value):
      raise ValueError("min_score must be finite")
    return value


class SemanticRetrievalRequest(RankedRequest):
  query: Nonblank
  profile: EmbeddingProfileID | None = None
  options: VectorRetrievalOptions = pydantic.Field(default_factory=VectorRetrievalOptions)

  def _ranking(self) -> tuple[int, dict]:
    conditions = self.model_dump(
      mode="json", exclude={"cursor": True, "options": {"limit"}}, exclude_none=True
    )
    conditions["options"]["entity_types"] = sorted(self.options.entity_types)
    return self.options.limit, conditions


@dataclass(frozen=True)
class QueryEmbedding:
  first: Vector
  rest: tuple[Vector, ...] = ()


class PassageEvidence(pydantic.BaseModel):
  source: int
  start: int
  end: int


class BlockSemanticRetrievalMatch(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["block"] = "block"
  entity: BlockModel
  score: float = pydantic.Field(ge=-1, le=1)
  passage: PassageEvidence | None = pydantic.Field(
    default=None, exclude_if=lambda value: value is None
  )


class RelationSemanticRetrievalMatch(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["relation"] = "relation"
  entity: RelationModel
  score: float = pydantic.Field(ge=-1, le=1)
  passage: PassageEvidence | None = pydantic.Field(
    default=None, exclude_if=lambda value: value is None
  )


SemanticRetrievalMatch: typing.TypeAlias = typing.Annotated[
  BlockSemanticRetrievalMatch | RelationSemanticRetrievalMatch,
  pydantic.Field(discriminator="type"),
]


class SemanticRetrievalResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  profile: EmbeddingProfileID
  metric: typing.Literal["cosine"] = "cosine"
  matches: tuple[SemanticRetrievalMatch, ...]
  next_cursor: SearchCursor | None = None


class EmbeddingMaintenanceDiagnostic(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  entity_type: SemanticEntityType
  entity: int
  outcome: typing.Literal["unavailable", "failed"]
  reason: str


class EmbeddingMaintenanceReport(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  profile: EmbeddingProfileID
  embedded: int = 0
  unavailable: int = 0
  failed: int = 0
  diagnostics: tuple[EmbeddingMaintenanceDiagnostic, ...] = ()
