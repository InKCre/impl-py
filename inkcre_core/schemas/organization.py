import typing

import pydantic

from inkcre_core.database_contract.jobs import (
  MediaInterpretationJobParameters as MediaInterpretationJobParameters,
  MediaInterpretationRequest as MediaInterpretationRequest,
  RuminationRequest as RuminationRequest,
)
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.info_base.block import BlockID as BlockID, MediaModality
from inkcre_core.schemas.info_base.main import GraphForm, NegativeBlockID


class RuminationConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  """Deployment selection of one reusable Agent definition."""

  agent: int


class MediaInterpretationConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  """Deployment selection of independent modality-oriented Agents."""

  image_agent: int
  audio_agent: int
  video_agent: int


MediaInterpretationFailure: typing.TypeAlias = typing.Literal[
  "unavailable", "failed", "no_output"
]


class MediaInterpretationDiagnostic(pydantic.BaseModel, extra="forbid", frozen=True):
  block: int
  modality: MediaModality
  outcome: MediaInterpretationFailure
  reason: str


class MediaInterpretationReport(pydantic.BaseModel, extra="forbid", frozen=True):
  selected: int = 0
  interpreted: int = 0
  unavailable: int = 0
  failed: int = 0
  no_output: int = 0
  diagnostics: tuple[MediaInterpretationDiagnostic, ...] = ()
  next_after_block: int | None = pydantic.Field(
    default=None, exclude_if=lambda value: value is None
  )


class GetDraftGraphSchemaInput(pydantic.BaseModel, extra="forbid", frozen=True):
  """Generic schema-discovery input narrowed when an Agent run binds Tools."""

  resolver_types: tuple[str, ...]


class DraftGraphInput(pydantic.BaseModel, extra="forbid"):
  """Generic draft request; Resolver input is validated by its bound run model."""

  _resolver_input: pydantic.BaseModel = pydantic.PrivateAttr()
  resolver_type: str
  input: dict[str, JSONValue] = pydantic.Field(
    description="Arguments matching the selected Resolver's input_schema."
  )
  local_block_id_start: NegativeBlockID = pydantic.Field(
    default=-1, description="First temporary ID; keep IDs disjoint when combining drafts."
  )


class SubmitGraphInput(pydantic.BaseModel, extra="forbid", frozen=True):
  """The sole rumination Tool input that can mutate the info-base graph."""

  graph: GraphForm
