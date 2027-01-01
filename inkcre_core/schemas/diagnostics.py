"""Complete counts and representative examples are separate report contracts."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


DiagnosticStage = Literal[
  "lexical.filename",
  "lexical.extract",
  "lexical.project",
  "lexical.store",
  "semantic.project",
  "semantic.embed",
  "semantic.embed_and_store",
  "media.read",
  "media.decode",
  "media.embed",
  "media.interpret",
]


class DiagnosticGroup(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True)

  stage: DiagnosticStage
  outcome: Literal["failed", "unavailable", "no_output"]
  reason: str
  count: int
  status: int | None = Field(default=None, exclude_if=lambda v: v is None)
  category: str | None = Field(default=None, exclude_if=lambda v: v is None)
  error_type: str | None = Field(default=None, exclude_if=lambda v: v is None)
  sample_request_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
  retry_seconds: int | None = Field(default=None, exclude_if=lambda v: v is None)


class DiagnosticReport(BaseModel):
  model_config = ConfigDict(extra="forbid", frozen=True)

  diagnostic_groups: tuple[DiagnosticGroup, ...] = Field(
    default=(), exclude_if=lambda v: not v
  )
  diagnostics_omitted: int = Field(default=0, exclude_if=lambda n: not n)
