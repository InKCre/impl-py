from functools import cache
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from inkcre_core.schemas.retrieval import RetrievalItem

RETRIEVAL_PROGRAM_CAPABILITY = "core.retrieval_program.v2"


class RetrievalProgramRequest(BaseModel):
  model_config = ConfigDict(extra="forbid")

  script: str = Field(min_length=1, max_length=32768)
  session: UUID | None = None


class ProgramDiagnostic(BaseModel):
  kind: Literal["preflight", "runtime", "limit", "session_expired"]
  message: str
  line: int | None = None
  column: int | None = None
  limit: str | None = None


class RetrievalProgramResult(BaseModel):
  items: list[RetrievalItem] | None = None
  value: JsonValue = None
  session: UUID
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
    "Pass the returned session to continue with the saved variables.\n\n" + script_api()
  )
