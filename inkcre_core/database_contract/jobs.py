"""Built-in Job inputs and catalog facts. Importing them never registers executors."""

from dataclasses import dataclass
from typing import ClassVar, Literal

import pydantic


type SourceCommand = Literal["collect", "backfill"]


class SourceCollectParameters(pydantic.BaseModel, extra="forbid"):
  """Parameters of the exact ordinary Source Job type."""

  command: ClassVar[SourceCommand] = "collect"
  source: int
  config: dict[str, object] = pydantic.Field(default_factory=dict)


class SourceBackfillParameters(SourceCollectParameters):
  """Parameters of the exact historical Source Job type."""

  command = "backfill"


class LexicalMaintenanceOptions(pydantic.BaseModel, extra="forbid", frozen=True):
  max_records: int = pydantic.Field(default=100, ge=1)
  scan_page_size: int = pydantic.Field(default=100, ge=1)
  diagnostic_limit: int = pydantic.Field(default=20, ge=0)
  after_block: int = pydantic.Field(
    default=0, ge=0, le=2147483647, exclude_if=lambda value: value == 0
  )
  rebuild_cutoff: pydantic.AwareDatetime | None = pydantic.Field(
    default=None, exclude_if=lambda value: value is None
  )


class LexicalMaintenanceJobParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  options: LexicalMaintenanceOptions = pydantic.Field(
    default_factory=LexicalMaintenanceOptions
  )


class EmbeddingMaintenanceOptions(pydantic.BaseModel, extra="forbid", frozen=True):
  """Peer-local bounds for one resumable maintenance invocation."""

  max_embeddings: int = pydantic.Field(default=100, ge=1)
  batch_size: int = pydantic.Field(default=20, ge=1)
  scan_page_size: int = pydantic.Field(default=100, ge=1)
  diagnostic_limit: int = pydantic.Field(default=20, ge=0)


class EmbeddingMaintenanceJobParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  profile: int | None = None
  options: EmbeddingMaintenanceOptions = pydantic.Field(
    default_factory=EmbeddingMaintenanceOptions
  )


class SemanticMaintainParameters(EmbeddingMaintenanceJobParameters):
  """Automatic work may only consume enabled index targets."""

  automatic: bool = False


class MediaInterpretationJobParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  after_block: int | None = pydantic.Field(
    default=None,
    ge=0,
    le=2147483647,
    description="Scan missing media by Block ID, starting strictly after this ID.",
    exclude_if=lambda value: value is None,
  )
  retry_deferred: bool = pydantic.Field(
    default=False,
    description=(
      "Include media previously deferred after abstention, unavailable input, or "
      "permanent media errors."
    ),
    exclude_if=lambda value: not value,
  )


class RuminationRequest(pydantic.BaseModel, extra="forbid", frozen=True):
  """Explicit request to reconsider one focal Block."""

  block: int


class MediaInterpretationRequest(pydantic.BaseModel, extra="forbid", frozen=True):
  """Interpret one media Block, optionally revising an existing interpretation."""

  block: int
  recompute: bool = False


class AutomaticOrganizationJobParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  max_seeds: int = pydantic.Field(default=10, ge=3, le=100)


class ReferenceExpansionParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  """Discover direct references or collect a selection of them."""

  block: pydantic.PositiveInt
  action: Literal["discover", "collect"] = "discover"
  urls: list[str] | None = pydantic.Field(default=None, min_length=1)
  source: pydantic.PositiveInt | None = pydantic.Field(
    default=None, description="Explicit destination Source for missing originals."
  )
  automatic_collection: pydantic.PositiveInt | None = None

  @pydantic.model_validator(mode="after")
  def validate_selection(self):
    if self.automatic_collection is not None and (
      self.action != "collect" or self.urls is not None or self.source is not None
    ):
      raise ValueError("Automatic selection uses the collection rule")
    return self


class SummarizeBlock(pydantic.BaseModel, extra="forbid", frozen=True):
  block: pydantic.PositiveInt
  model: pydantic.PositiveInt


class SummarizeReferences(pydantic.BaseModel, extra="forbid", frozen=True):
  references_of: pydantic.PositiveInt
  model: pydantic.PositiveInt
  urls: list[str] | None = pydantic.Field(default=None, min_length=1)


class MaterialSummaryParameters(pydantic.RootModel[SummarizeBlock | SummarizeReferences]):
  """Summarize a Block or the distinct originals already linked from a Block."""


class AgentQueryJobParameters(pydantic.BaseModel, extra="forbid", frozen=True):
  sink: int
  query: str = pydantic.Field(min_length=1)


@dataclass(frozen=True)
class JobDefinition[P: pydantic.BaseModel]:
  id: str
  description: str
  parameters_model: type[P]
  default_timeout_seconds: int


def _automatic(
  behavior: str, description: str
) -> JobDefinition[AutomaticOrganizationJobParameters]:
  return JobDefinition(
    f"core.organization.{behavior}.automatic.v1",
    description,
    AutomaticOrganizationJobParameters,
    1800,
  )


SOURCE_COLLECT = JobDefinition(
  "core.source.collect.v1",
  "Run one ordinary collection command for a configured Source.",
  SourceCollectParameters,
  300,
)
SOURCE_BACKFILL = JobDefinition(
  "core.source.backfill.v1",
  "Run one exact historical collection command for a configured Source.",
  SourceBackfillParameters,
  1800,
)
LEXICAL_MAINTAIN = JobDefinition(
  "core.feature_retrieval.lexical.maintain.v1",
  "Maintain missing or stale Block lexical projection records.",
  LexicalMaintenanceJobParameters,
  900,
)
LEXICAL_REBUILD = JobDefinition(
  "core.feature_retrieval.lexical.rebuild.v1",
  "Rebuild Block lexical records present before invocation.",
  LexicalMaintenanceJobParameters,
  1800,
)
LEXICAL_AUTO_MAINTAIN = JobDefinition(
  "core.feature_retrieval.lexical.maintain_automatic.v1",
  "Index existing Block content as part of the automatic lexical sweep.",
  LexicalMaintenanceJobParameters,
  900,
)
SEMANTIC_MAINTAIN = JobDefinition(
  "core.semantic_retrieval.maintain.v1",
  "Maintain missing or stale semantic embedding records.",
  SemanticMaintainParameters,
  900,
)
SEMANTIC_REBUILD = JobDefinition(
  "core.semantic_retrieval.rebuild.v1",
  "Rebuild semantic embedding records present before invocation.",
  EmbeddingMaintenanceJobParameters,
  1800,
)
MEDIA_INTERPRETATION = JobDefinition(
  "core.organization.media_interpretation.v1",
  "Interpret missing image, audio, and video Blocks through configured Agents.",
  MediaInterpretationJobParameters,
  1800,
)
EXPLICIT_RUMINATION = JobDefinition(
  "core.organization.rumination.explicit.v1",
  "Reconsider one explicitly selected Block through rumination.",
  RuminationRequest,
  1800,
)
RUMINATION = _automatic(
  "rumination", "Automatically reconsider bounded information seeds through rumination."
)
SUPERSESSION = _automatic(
  "supersession", "Automatically judge bounded scoped-supersession candidates."
)
REFINEMENT = _automatic(
  "refinement", "Automatically judge bounded non-dominating refinement candidates."
)
EVIDENCE_STANCE = _automatic(
  "evidence-stance", "Automatically judge bounded attributable evidence stances."
)
SYNTHESIS = _automatic(
  "synthesis", "Automatically create bounded provenance-preserving syntheses."
)
REFERENT_ANCHORING = _automatic(
  "existing-referent-anchoring",
  "Automatically anchor bounded mentions to existing referents.",
)
DUPLICATE_ASSERTION = _automatic(
  "duplicate-assertion",
  "Automatically judge bounded provenance-aware duplicate assertions.",
)
REFERENCE_EXPANSION = JobDefinition(
  "core.organization.expand-references.v1",
  "Discover direct references or collect selected originals of a Block.",
  ReferenceExpansionParameters,
  1800,
)
MATERIAL_SUMMARY = JobDefinition(
  "core.organization.summarize.v1",
  "Summarize existing material independently of collection.",
  MaterialSummaryParameters,
  1800,
)
EXPLICIT_MEDIA_INTERPRETATION = JobDefinition(
  "core.organization.media_interpretation.explicit.v1",
  "Interpret one explicitly selected media Block, with optional recomputation.",
  MediaInterpretationRequest,
  1800,
)
AGENT_QUERY = JobDefinition(
  "core.sink.agent-query.v1",
  "Answer one information need through an enabled Agent Query Sink.",
  AgentQueryJobParameters,
  300,
)

BUILTINS = (
  SOURCE_COLLECT,
  SOURCE_BACKFILL,
  LEXICAL_MAINTAIN,
  LEXICAL_REBUILD,
  LEXICAL_AUTO_MAINTAIN,
  SEMANTIC_MAINTAIN,
  SEMANTIC_REBUILD,
  MEDIA_INTERPRETATION,
  EXPLICIT_RUMINATION,
  RUMINATION,
  SUPERSESSION,
  REFINEMENT,
  EVIDENCE_STANCE,
  SYNTHESIS,
  REFERENT_ANCHORING,
  DUPLICATE_ASSERTION,
  REFERENCE_EXPANSION,
  MATERIAL_SUMMARY,
  EXPLICIT_MEDIA_INTERPRETATION,
  AGENT_QUERY,
)
