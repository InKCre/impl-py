"""Contracts for exact Organization behaviors and their Agent adapters."""

import typing

import pydantic

from inkcre_core.configuration import PERSIST_CONFIG_SECRETS
from inkcre_core.schemas.graph_navigation_retrieval import (
  GraphModel,
)
from inkcre_core.schemas.info_base.block import BlockID, ResolverType
from inkcre_core.schemas.info_base.relation import RelationID


class BehaviorAgentConfig(pydantic.BaseModel):
  """Deployment selection of one purpose-built Agent definition."""

  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  agent: int


class OpenSubtitlesLookupConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

  api_key: pydantic.SecretStr
  username: str | None = None
  password: pydantic.SecretStr | None = None
  base_url: str = "https://api.opensubtitles.com/api/v1"
  user_agent: str = "InKCre v0.15.0"
  languages: tuple[str, ...] = ("zh-cn", "zh-tw", "en")

  @pydantic.field_serializer("api_key", "password", when_used="json")
  def serialize_credential(
    self, value: pydantic.SecretStr | None, info: pydantic.FieldSerializationInfo
  ) -> str | None:
    if value is None:
      return None
    if info.context and info.context.get(PERSIST_CONFIG_SECRETS):
      return value.get_secret_value()
    return str(value)


class VideoOrganizationConfig(BehaviorAgentConfig):
  """Select the video Agent and optional faithful evidence providers."""

  model_config = pydantic.ConfigDict(hide_input_in_errors=True)

  asr_model: int | None = None
  ocr_model: int | None = None
  subtitle_lookup: OpenSubtitlesLookupConfig | None = None


class AutomaticOrganizationJobParameters(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  max_seeds: int = pydantic.Field(default=10, ge=3, le=100)


class RelationWriteResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  relation_id: RelationID
  created: bool


class VideoOrganizationProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  video_block_id: BlockID
  markdown: str = pydantic.Field(min_length=1)
  previous_interpretation_block_id: BlockID | None = None

  @pydantic.field_validator("markdown")
  @classmethod
  def non_empty_markdown(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("markdown must not be empty")
    return value


class VideoOrganizationWriteResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  interpretation_block_id: BlockID
  interpretation_created: bool
  interpretation: RelationWriteResult
  edited: RelationWriteResult | None = None


class CandidateWriteResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  descriptor_block_id: BlockID
  relation_id: RelationID
  created: bool


class SupersessionProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  successor_block_id: BlockID
  predecessor_block_id: BlockID


class RefinementProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  refinement_block_id: BlockID
  predecessor_block_id: BlockID


class EvidenceStanceProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  evidence_block_id: BlockID
  assertion_block_id: BlockID
  stance: typing.Literal["supports", "challenges"]


class SynthesisProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  text: str
  source_block_ids: tuple[BlockID, ...] = pydantic.Field(
    min_length=2, description="Actual contributing sources, not all inspected context."
  )
  previous_synthesis_block_id: BlockID | None = pydantic.Field(
    default=None, description="Earlier synthesis revised through an edited relation."
  )

  @pydantic.field_validator("text")
  @classmethod
  def non_empty_text(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("text must not be empty")
    return value

  @pydantic.field_validator("source_block_ids")
  @classmethod
  def distinct_sources(cls, value: tuple[BlockID, ...]) -> tuple[BlockID, ...]:
    if len(set(value)) != len(value):
      raise ValueError("source_block_ids must be distinct")
    return value


class SynthesisWriteResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  synthesis_block_id: BlockID
  synthesis_created: bool
  basis: tuple[RelationWriteResult, ...]
  edited: RelationWriteResult | None = None


class ExistingReferentAnchorProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  source_block_id: BlockID
  selected_text: str = pydantic.Field(
    description="Minimal sufficient referring fragment from the source."
  )
  referent_block_id: BlockID

  @pydantic.field_validator("selected_text")
  @classmethod
  def non_empty_selected_text(cls, value: str) -> str:
    if not value.strip():
      raise ValueError("selected_text must not be empty")
    return value


class ExistingReferentAnchorResult(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  fragment_block_id: BlockID
  fragment_created: bool
  has_mention: RelationWriteResult | None
  refers_to: RelationWriteResult


class DuplicateAssertionProposal(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  left_block_id: BlockID
  right_block_id: BlockID


class RecordOrganizationCandidateInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block_id: BlockID
  behavior: ResolverType


class SupersessionLineage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  graph: GraphModel
  current_block_ids: tuple[BlockID, ...]
  truncated: bool
  cycle_detected: bool
