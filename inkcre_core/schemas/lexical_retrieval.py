from dataclasses import dataclass
import datetime
import math
import typing

import pydantic
from inkcre_core.schemas.diagnostics import DiagnosticReport
import sqlalchemy
import sqlalchemy.dialects.postgresql
import sqlmodel

from inkcre_core.database_contract.jobs import (
  LexicalMaintenanceOptions as LexicalMaintenanceOptions,
  LexicalMaintenanceJobParameters as LexicalMaintenanceJobParameters,
)
from inkcre_core.schemas.retrieval import EvidenceTarget, QueryText
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.pagination import (
  DEFAULT_SEARCH_LIMIT,
  RankedRequest,
  SearchCursor,
  SearchLimit,
)


LexicalEvidence: typing.TypeAlias = typing.Literal[
  "label_exact",
  "label_substring",
  "text_substring",
  "terms",
]


@dataclass(frozen=True)
class LexicalProjection:
  block: int
  block_updated_at: datetime.datetime
  label: str
  text: str | None
  shallow: bool


class BlockLexicalRecordModel(sqlmodel.SQLModel, table=True):
  """Rebuildable Resolver projection owned only by lexical retrieval."""

  __tablename__ = "block_lexical_records"  # type: ignore
  __table_args__ = (
    sqlalchemy.Index(
      "block_lexical_records_search_vector_idx",
      "search_vector",
      postgresql_using="gin",
    ),
    sqlalchemy.Index(
      "block_lexical_records_label_trgm_idx",
      "label",
      postgresql_using="gin",
      postgresql_ops={"label": "gin_trgm_ops"},
    ),
    sqlalchemy.Index(
      "block_lexical_records_text_trgm_idx",
      "text",
      postgresql_using="gin",
      postgresql_ops={"text": "gin_trgm_ops"},
    ),
  )

  block: int = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      sqlalchemy.Integer,
      sqlalchemy.ForeignKey("blocks.id", onupdate="CASCADE", ondelete="CASCADE"),
      primary_key=True,
    )
  )
  label: str = sqlmodel.Field(sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=False))
  text: str | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(sqlalchemy.Text, nullable=True),
  )
  search_vector: str = sqlmodel.Field(
    sa_column=sqlalchemy.Column(
      sqlalchemy.dialects.postgresql.TSVECTOR,
      nullable=False,
    )
  )
  created_at: datetime.datetime = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.TIMESTAMP(timezone=True),
      nullable=False,
      server_default=sqlalchemy.text("CURRENT_TIMESTAMP"),
    ),
  )
  updated_at: datetime.datetime = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(
      sqlalchemy.TIMESTAMP(timezone=True),
      nullable=False,
      server_default=sqlalchemy.text("CURRENT_TIMESTAMP"),
    ),
  )
  projected_block_updated_at: datetime.datetime | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(sqlalchemy.TIMESTAMP(timezone=True), nullable=True),
  )
  content_pending_at: datetime.datetime | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(sqlalchemy.TIMESTAMP(timezone=True), nullable=True),
  )
  shallow_projection_at: datetime.datetime | None = sqlmodel.Field(
    default=None,
    sa_column=sqlalchemy.Column(sqlalchemy.TIMESTAMP(timezone=True), nullable=True),
  )


class LexicalRetrievalRequest(RankedRequest):
  query: QueryText
  limit: SearchLimit = DEFAULT_SEARCH_LIMIT
  filters: BlockQueryFilters | None = None


class LexicalTargetsRequest(LexicalRetrievalRequest):
  evidence_for: EvidenceTarget | None = None

  @pydantic.model_validator(mode="after")
  def _validate_evidence(self):
    if self.evidence_for is not None and self.filters and self.filters.has_conditions:
      raise ValueError("Evidence lookup requires an unfiltered reading target")
    return self


class _LexicalMatch[T](pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: T
  label: str
  excerpt: str
  evidence: LexicalEvidence
  rank: float = pydantic.Field(ge=0)

  @pydantic.field_validator("rank")
  @classmethod
  def finite_rank(cls, value: float) -> float:
    if not math.isfinite(value):
      raise ValueError("rank must be finite")
    return value


class LexicalRetrievalMatch(_LexicalMatch[BlockModel]):
  pass


class LexicalBlockRef(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  id: int
  resolver: str


class LexicalMatchSummary(_LexicalMatch[LexicalBlockRef]):
  """A matching block can be opened by ID without sending its body with the target."""


class LexicalRetrievalResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  matches: tuple[LexicalRetrievalMatch, ...]
  next_cursor: SearchCursor | None = None


class LexicalTarget(pydantic.BaseModel):
  """A full reading target with version-checked evidence, compact on request."""

  block: BlockModel
  label: str
  matches_total: int
  matches: tuple[LexicalRetrievalMatch | LexicalMatchSummary, ...] = pydantic.Field(
    min_length=1
  )


class LexicalTargets(pydantic.BaseModel):
  groups: tuple[LexicalTarget, ...]
  next_cursor: SearchCursor | None = None


class LexicalMaintenanceDiagnostic(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  outcome: typing.Literal["unavailable", "failed"]
  reason: str


class LexicalMaintenanceReport(DiagnosticReport):
  indexed: int = 0
  unavailable: int = 0
  failed: int = 0
  deferred: int = 0
  supplementary_failures: int = pydantic.Field(default=0, exclude_if=lambda n: not n)
  diagnostics: tuple[LexicalMaintenanceDiagnostic, ...] = ()
  next_after_block: int | None = None
  rebuild_cutoff: pydantic.AwareDatetime | None = None


class LexicalProjectionCoverage(pydantic.BaseModel):
  total: int
  missing_count: int
  stale_count: int
  content_pending_count: int = pydantic.Field(default=0, exclude_if=lambda n: not n)

  @pydantic.computed_field
  @property
  def missing(self) -> bool:
    return self.missing_count > 0

  @pydantic.computed_field
  @property
  def stale(self) -> bool:
    return self.stale_count > 0
