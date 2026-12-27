from functools import cache
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, JsonValue

from inkcre_core.schemas.retrieval import FeatureError, RetrievalItem

RETRIEVAL_PROGRAM_CAPABILITY = "core.retrieval_program.v2"
PAGED_RETRIEVAL_PROGRAM_CAPABILITY = "core.retrieval_program.v3"


MAX_SCRIPT_BYTES = 32 * 1024
ProgramSource = Annotated[str, Field(min_length=1, max_length=MAX_SCRIPT_BYTES)]


class RetrievalProgramRequest(BaseModel, extra="forbid"):
  script: ProgramSource
  session: UUID | None = Field(
    default=None,
    description="Continue the latest state of this session. Its ID remains unchanged.",
  )


class ProgramDiagnostic(BaseModel):
  kind: Literal["preflight", "runtime", "limit", "session_expired", "session_conflict"]
  message: str
  line: int | None = None
  column: int | None = None
  limit: str | None = None
  feature_error: FeatureError | None = Field(
    default=None, exclude_if=lambda value: value is None
  )


class RetrievalProgramResult(BaseModel):
  items: list[RetrievalItem] | None = None
  value: JsonValue = None
  session: UUID = Field(description="Stable ID assigned on the first successful turn.")
  diagnostics: list[ProgramDiagnostic] = Field(default_factory=list)


class ProgramError(Exception):
  def __init__(self, diagnostic: ProgramDiagnostic):
    super().__init__(diagnostic.message)
    self.diagnostic = diagnostic


def limit_error(limit: str, message: str) -> ProgramError:
  return ProgramError(ProgramDiagnostic(kind="limit", limit=limit, message=message))


@cache
def script_api() -> str:
  from importlib.resources import files

  return (
    files("inkcre_core")
    .joinpath("business/retrieval_program/retrieval.pyi")
    .read_text(encoding="utf-8")
  )


def script_help() -> str:
  return (
    "Run a read-only Python retrieval script. The following names are preloaded. "
    "Return a Query, a list of Hit, or a JSON value as the final expression. "
    "Reuse the same session ID to continue with the latest saved variables. "
    "Concurrent turns can return session_conflict. Retry with the same ID.\n\n"
    + script_api()
  )
