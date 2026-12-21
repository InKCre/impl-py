"""Built-in Job inputs and catalog facts. Importing them never registers executors."""

from dataclasses import dataclass
from typing import ClassVar, Literal

import pydantic


type SourceCommand = Literal["collect", "backfill"]


class SourceCollectParameters(pydantic.BaseModel):
  """Parameters of the exact ordinary Source Job type."""

  model_config = pydantic.ConfigDict(extra="forbid")

  command: ClassVar[SourceCommand] = "collect"
  source: int
  config: dict[str, object] = pydantic.Field(default_factory=dict)


class SourceBackfillParameters(SourceCollectParameters):
  """Parameters of the exact historical Source Job type."""

  command = "backfill"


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


class LexicalMaintenanceJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  options: LexicalMaintenanceOptions = pydantic.Field(
    default_factory=LexicalMaintenanceOptions
  )


class EmbeddingMaintenanceOptions(pydantic.BaseModel):
  """Peer-local bounds for one resumable maintenance invocation."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  max_embeddings: int = pydantic.Field(default=100, ge=1)
  batch_size: int = pydantic.Field(default=20, ge=1)
  scan_page_size: int = pydantic.Field(default=100, ge=1)
  diagnostic_limit: int = pydantic.Field(default=20, ge=0)


class EmbeddingMaintenanceJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  profile: int | None = None
  options: EmbeddingMaintenanceOptions = pydantic.Field(
    default_factory=EmbeddingMaintenanceOptions
  )


class MediaInterpretationJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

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


class RuminationRequest(pydantic.BaseModel):
  """Explicit request to reconsider one focal Block."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int


class MediaInterpretationRequest(pydantic.BaseModel):
  """Interpret one media Block, optionally revising an existing interpretation."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  recompute: bool = False


class AutomaticOrganizationJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  max_seeds: int = pydantic.Field(default=10, ge=3, le=100)


class ReferenceExpansionParameters(pydantic.BaseModel):
  """Discover direct references or collect a selection of them."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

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


class SummarizeBlock(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: pydantic.PositiveInt
  model: pydantic.PositiveInt


class SummarizeReferences(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  references_of: pydantic.PositiveInt
  model: pydantic.PositiveInt
  urls: list[str] | None = pydantic.Field(default=None, min_length=1)


class MaterialSummaryParameters(pydantic.RootModel[SummarizeBlock | SummarizeReferences]):
  """Summarize a Block or the distinct originals already linked from a Block."""


class AgentQueryJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  sink: int
  query: str = pydantic.Field(min_length=1)


@dataclass(frozen=True)
class JobDefinition[P: pydantic.BaseModel]:
  id: str
  description: str
  parameters_model: type[P]
  default_timeout_seconds: int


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
  EmbeddingMaintenanceJobParameters,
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
RUMINATION = JobDefinition(
  "core.organization.rumination.automatic.v1",
  "Automatically reconsider bounded information seeds through rumination.",
  AutomaticOrganizationJobParameters,
  1800,
)
SUPERSESSION = JobDefinition(
  "core.organization.supersession.automatic.v1",
  "Automatically judge bounded scoped-supersession candidates.",
  AutomaticOrganizationJobParameters,
  1800,
)
REFINEMENT = JobDefinition(
  "core.organization.refinement.automatic.v1",
  "Automatically judge bounded non-dominating refinement candidates.",
  AutomaticOrganizationJobParameters,
  1800,
)
EVIDENCE_STANCE = JobDefinition(
  "core.organization.evidence-stance.automatic.v1",
  "Automatically judge bounded attributable evidence stances.",
  AutomaticOrganizationJobParameters,
  1800,
)
SYNTHESIS = JobDefinition(
  "core.organization.synthesis.automatic.v1",
  "Automatically create bounded provenance-preserving syntheses.",
  AutomaticOrganizationJobParameters,
  1800,
)
REFERENT_ANCHORING = JobDefinition(
  "core.organization.existing-referent-anchoring.automatic.v1",
  "Automatically anchor bounded mentions to existing referents.",
  AutomaticOrganizationJobParameters,
  1800,
)
DUPLICATE_ASSERTION = JobDefinition(
  "core.organization.duplicate-assertion.automatic.v1",
  "Automatically judge bounded provenance-aware duplicate assertions.",
  AutomaticOrganizationJobParameters,
  1800,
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
