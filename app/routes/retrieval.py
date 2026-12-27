import typing

import fastapi
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.responses import JSONResponse, PlainTextResponse

from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.business.semantic_retrieval import (
  SemanticRetrievalManager,
  SemanticRetrievalNotConfiguredError,
  EmbeddingProfileNotFoundError,
)
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.peer import PeerRef
from inkcre_core.schemas.lexical_retrieval import (
  LexicalRetrievalRequest,
  LexicalRetrievalResult,
)
from inkcre_core.schemas.retrieval_program import (
  RETRIEVAL_PROGRAM_CAPABILITY,
  PAGED_RETRIEVAL_PROGRAM_CAPABILITY,
  RetrievalProgramRequest,
  RetrievalProgramResult,
  ProgramDiagnostic,
  ProgramError,
  script_api,
)
from inkcre_core.schemas.semantic_retrieval import SemanticRetrievalRequest

from .entities import relation_record


ROUTER = fastapi.APIRouter(tags=["retrieval"])

PROGRAMS_INBOUNDS = tuple(
  PeerHTTPInbound(capability=capability, method="POST", path="/retrieval/programs")
  for capability in (RETRIEVAL_PROGRAM_CAPABILITY, PAGED_RETRIEVAL_PROGRAM_CAPABILITY)
)


class _ProgramRoute(APIRoute):
  @typing.override
  def get_route_handler(self):
    handle = super().get_route_handler()

    async def handle_program(request: fastapi.Request) -> fastapi.Response:
      try:
        return await handle(request)
      except RequestValidationError as error:
        if any(issue["type"] == "string_too_long" for issue in error.errors()):
          return _program_error(
            ProgramDiagnostic(
              kind="limit",
              limit="script_size",
              message="Script exceeds 32 KiB",
            ),
            429,
          )
        return _program_error(
          ProgramDiagnostic(
            kind="preflight",
            message="Expected {script: string, session?: UUID}",
          ),
          422,
        )

    return handle_program


_PROGRAM_ROUTER = fastapi.APIRouter(route_class=_ProgramRoute)


def _program_error(diagnostic: ProgramDiagnostic, status_code: int) -> JSONResponse:
  return JSONResponse(diagnostic.model_dump(exclude_none=True), status_code=status_code)


@ROUTER.get("/retrieval/programs/help", response_class=PlainTextResponse)
async def retrieval_program_help() -> str:
  return script_api()


@_PROGRAM_ROUTER.post(
  "/retrieval/programs",
  response_model=RetrievalProgramResult,
  responses={status: {"model": ProgramDiagnostic} for status in (409, 410, 422, 429, 504)},
)
async def retrieve_program(
  body: RetrievalProgramRequest,
) -> RetrievalProgramResult | JSONResponse:
  from inkcre_core.business.retrieval_program import run_retrieval_program

  try:
    return await run_retrieval_program(body)
  except ProgramError as error:
    diagnostic = error.diagnostic
    status = {
      "preflight": 422,
      "runtime": 422,
      "limit": 429,
      "session_expired": 410,
      "session_conflict": 409,
    }[diagnostic.kind]
    if diagnostic.limit in {"request_time", "worker_timeout"}:
      status = 504
    return _program_error(diagnostic, status)


ROUTER.include_router(_PROGRAM_ROUTER)


@ROUTER.post("/retrieval/lexical")
async def retrieve_lexical(
  body: LexicalRetrievalRequest, route_to_peer: PeerRef | None = None
) -> LexicalRetrievalResult:
  return await LexicalRetrievalManager.retrieve(
    body.query,
    body.limit,
    filters=body.filters,
    route_to_peer=route_to_peer,
    cursor=body.cursor,
  )


@ROUTER.post("/retrieval/semantic")
async def retrieve_semantic(
  body: SemanticRetrievalRequest, route_to_peer: PeerRef | None = None
) -> dict[str, typing.Any]:
  try:
    result = await SemanticRetrievalManager.retrieve(
      body.query,
      body.profile,
      body.options,
      route_to_peer=route_to_peer,
      cursor=body.cursor,
    )
  except SemanticRetrievalNotConfiguredError as error:
    raise fastapi.HTTPException(409, str(error)) from error
  except EmbeddingProfileNotFoundError as error:
    raise fastapi.HTTPException(404, str(error)) from error
  projected = result.model_dump(mode="json")
  for match, output in zip(result.matches, projected["matches"]):
    if match.type == "relation":
      output["entity"] = relation_record(match.entity)
  return projected


@ROUTER.get("/embedding-profiles")
async def list_embedding_profiles(
  limit: int | None = fastapi.Query(None, gt=0), cursor: int | None = None
) -> dict[str, typing.Any]:
  rows, next_cursor = await SemanticRetrievalManager.list_profiles(
    limit=limit, cursor=cursor
  )
  return {"profiles": rows, "next_cursor": next_cursor}


@ROUTER.get("/embedding-profiles/{profile_id}")
async def get_embedding_profile(profile_id: int) -> EmbeddingProfileModel:
  result = await SemanticRetrievalManager.get_profile(profile_id)
  if result is None:
    raise fastapi.HTTPException(404, f"Embedding profile {profile_id} not found")
  return result
