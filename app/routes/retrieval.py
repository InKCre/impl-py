import typing
from collections.abc import Callable, Coroutine

import fastapi
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.business.retrieval_program import run_retrieval_program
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
from inkcre_core.business.retrieval_program.contracts import (
  RETRIEVAL_PROGRAM_CAPABILITY,
  RetrievalProgramRequest,
  RetrievalProgramResult,
)
from inkcre_core.schemas.semantic_retrieval import SemanticRetrievalRequest

from .entities import relation_record


ROUTER = fastapi.APIRouter(tags=["retrieval"])

PROGRAMS_INBOUND = PeerHTTPInbound(
  capability=RETRIEVAL_PROGRAM_CAPABILITY, method="POST", path="/retrieval/programs"
)


class _ProgramRoute(APIRoute):
  @typing.override
  def get_route_handler(
    self,
  ) -> Callable[[fastapi.Request], Coroutine[typing.Any, typing.Any, fastapi.Response]]:
    handle = super().get_route_handler()

    async def handle_program(request: fastapi.Request) -> fastapi.Response:
      try:
        return await handle(request)
      except RequestValidationError as error:
        # The submitted input can contain numbers that cannot be encoded as JSON.
        raise RequestValidationError(
          [
            {"loc": issue["loc"], "msg": issue["msg"], "type": "invalid_arguments"}
            for issue in error.errors()
          ]
        ) from error

    return handle_program


_PROGRAM_ROUTER = fastapi.APIRouter(route_class=_ProgramRoute)


@_PROGRAM_ROUTER.post("/retrieval/programs", response_model_exclude_none=True)
async def retrieve_program(body: RetrievalProgramRequest) -> RetrievalProgramResult:
  return await run_retrieval_program(body.program)


ROUTER.include_router(_PROGRAM_ROUTER)


@ROUTER.post("/retrieval/lexical")
async def retrieve_lexical(
  body: LexicalRetrievalRequest, route_to_peer: PeerRef | None = None
) -> LexicalRetrievalResult:
  return await LexicalRetrievalManager.retrieve(
    body.query, body.limit, filters=body.filters, route_to_peer=route_to_peer
  )


@ROUTER.post("/retrieval/semantic")
async def retrieve_semantic(
  body: SemanticRetrievalRequest, route_to_peer: PeerRef | None = None
) -> dict[str, typing.Any]:
  try:
    result = await SemanticRetrievalManager.retrieve(
      body.query, body.profile, body.options, route_to_peer=route_to_peer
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
