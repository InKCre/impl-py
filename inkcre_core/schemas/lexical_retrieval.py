import datetime
import math
import typing

import pydantic
import sqlalchemy
import sqlalchemy.dialects.postgresql
import sqlmodel

from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters


LexicalEvidence: typing.TypeAlias = typing.Literal[
  "label_exact",
  "label_substring",
  "text_substring",
  "terms",
]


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


class LexicalRetrievalRequest(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  query: str
  limit: int = pydantic.Field(default=20, ge=1, le=20)
  filters: BlockQueryFilters | None = None

  @pydantic.field_validator("query")
  @classmethod
  def non_empty_query(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("query must not be empty")
    return value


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


class LexicalTarget(pydantic.BaseModel):
  """A full reading target with version-checked evidence, compact on request."""

  block: BlockModel
  label: str
  matches: tuple[LexicalRetrievalMatch | LexicalMatchSummary, ...] = pydantic.Field(
    min_length=1
  )


class LexicalTargets(pydantic.BaseModel):
  groups: tuple[LexicalTarget, ...]


class LexicalMaintenanceOptions(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  max_records: int = pydantic.Field(default=100, ge=1)
  scan_page_size: int = pydantic.Field(default=100, ge=1)
  diagnostic_limit: int = pydantic.Field(default=20, ge=0)
  after_block: int = pydantic.Field(default=0, ge=0, le=2147483647)
  rebuild_cutoff: pydantic.AwareDatetime | None = None

  @pydantic.model_serializer(mode="wrap")
  def serialize_options(self, handler: pydantic.SerializerFunctionWrapHandler):
    data = handler(self)
    if self.after_block == 0:
      data.pop("after_block", None)
    if self.rebuild_cutoff is None:
      data.pop("rebuild_cutoff", None)
    return data


class LexicalMaintenanceDiagnostic(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  outcome: typing.Literal["unavailable", "failed"]
  reason: str


class LexicalMaintenanceReport(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  indexed: int = 0
  unavailable: int = 0
  failed: int = 0
  deferred: int = 0
  diagnostics: tuple[LexicalMaintenanceDiagnostic, ...] = ()
  next_after_block: int | None = None
  rebuild_cutoff: pydantic.AwareDatetime | None = None


class LexicalProjectionCoverage(pydantic.BaseModel):
  missing: bool
  stale: bool


class LexicalMaintenanceJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  options: LexicalMaintenanceOptions = pydantic.Field(
    default_factory=LexicalMaintenanceOptions
  )
