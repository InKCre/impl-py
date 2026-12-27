"""Canonical results of AI media recognition."""

from typing import Self

import pydantic


class TranscriptionSegment(pydantic.BaseModel, extra="forbid", frozen=True):
  """One spoken passage timed relative to the supplied audio."""

  start_ms: int = pydantic.Field(ge=0)
  end_ms: int = pydantic.Field(ge=0)
  text: str

  @pydantic.model_validator(mode="after")
  def chronological(self) -> Self:
    if self.end_ms < self.start_ms:
      raise ValueError("end_ms must be at or after start_ms")
    return self


class TranscriptionResult(pydantic.BaseModel, extra="forbid", frozen=True):
  text: str
  segments: tuple[TranscriptionSegment, ...] = ()
  language: str | None = None


class OCRResult(pydantic.BaseModel, extra="forbid", frozen=True):
  text: str
