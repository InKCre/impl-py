"""Shared HTTP and MCP wire contract for reference-based media search."""

from dataclasses import dataclass
from inkcre_core.schemas.info_base.main import Vector
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

from inkcre_core.schemas.retrieval import EvidenceTarget


MEDIA_SOURCE_FAILURES = ("source_failed", "http_403", "http_404", "http_410")


class Region(BaseModel):
  """Normalized coordinates in the upright image."""

  model_config = ConfigDict(extra="forbid", strict=True)
  left: float = Field(ge=0, lt=1)
  top: float = Field(ge=0, lt=1)
  right: float = Field(gt=0, le=1)
  bottom: float = Field(gt=0, le=1)

  @model_validator(mode="after")
  def ordered(self) -> Self:
    if self.left >= self.right or self.top >= self.bottom:
      raise ValueError("Empty image region")
    return self


class MediaReference(BaseModel):
  model_config = ConfigDict(
    extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
  )
  block: EvidenceTarget | None = Field(default=None, description="Reference media block ID")
  image_base64: str | None = Field(
    default=None,
    min_length=1,
    max_length=14_000_000,
    repr=False,
    description="Temporary image or sketch, base64 without data URL prefix",
  )
  audio_base64: str | None = Field(
    default=None, min_length=1, max_length=14_000_000, repr=False
  )
  at_ms: int | None = Field(
    default=None,
    ge=0,
    le=2**53 - 1,
    description="Nearest indexed frame or sound window of block",
  )
  region: Region | None = None

  @model_validator(mode="after")
  def validate_reference(self) -> Self:
    if sum(x is not None for x in (self.image_base64, self.audio_base64, self.block)) != 1:
      raise ValueError("Supply exactly one reference")
    if self.at_ms is not None and not self.block:
      raise ValueError("at_ms requires a block")
    if self.region and self.audio_base64:
      raise ValueError("region requires a visual reference")
    return self


class MediaStatusRequest(BaseModel):
  model_config = ConfigDict(extra="forbid")
  profile: PositiveInt | None = None
  block: PositiveInt | None = None


class MediaSampleStatus(BaseModel):
  kind: str
  state: str
  at_ms: int | None = None


class MediaCoverage(BaseModel):
  block: int | None = None
  positions: list[MediaSampleStatus] = Field(default_factory=list)
  profile: int
  targets: dict[str, int]
  samples: dict[str, int]
  duplicates: int


@dataclass(frozen=True)
class Feature:
  kind: str
  at_ms: int
  digest: bytes
  dhash: str | None = None
  shape: Vector | None = None
  sound: Vector | None = None
  embedding: Vector | None = None
  state: str = "local"
