from datetime import datetime
import typing

import fastapi
import pydantic

from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.schemas.ai import EmbeddingProfileModel
from inkcre_core.schemas.lexical_retrieval import (
  LexicalRetrievalRequest,
  LexicalRetrievalResult,
  LexicalTargets,
)
from inkcre_core.schemas.peer import PeerRef
from inkcre_core.schemas.semantic_retrieval import (
  BlockSemanticRetrievalMatch,
  SemanticRetrievalRequest,
  SemanticRetrievalResult,
)

from .peer import peer_errors


ROUTER = fastapi.APIRouter()
LEXICAL = PeerHTTPInbound(
  LexicalRetrievalManager.peer_call.capability, "POST", "/lexical-retrieval"
)
TARGETS = PeerHTTPInbound(
  "core.feature_retrieval.lexical.targets.v1", "POST", "/lexical-retrieval/targets"
)
SEMANTIC = PeerHTTPInbound(
  SemanticRetrievalManager.peer_call.capability, "POST", "/semantic-retrieval"
)
PEER_INBOUNDS = (SEMANTIC, LEXICAL, TARGETS)


@ROUTER.post("/retrieval/lexical", tags=["retrieval"])
async def retrieve_lexical(
  body: LexicalRetrievalRequest, route_to_peer: PeerRef | None = None
) -> LexicalRetrievalResult:
  with peer_errors(LexicalRetrievalManager.peer_call, route_to_peer):
    return await LexicalRetrievalManager.retrieve(
      body.query, body.limit, filters=body.filters, route_to_peer=route_to_peer
    )


@ROUTER.post(LEXICAL.path, name="retrieve", tags=["lexical-retrieval"])
async def lexical_local(body: LexicalRetrievalRequest) -> LexicalRetrievalResult:
  return await retrieve_lexical(body)


@ROUTER.post(TARGETS.path, tags=["lexical-retrieval"])
async def retrieve_targets(
  body: LexicalRetrievalRequest, compact: bool = False
) -> LexicalTargets:
  """With compact=true, only matches[].block becomes {id, resolver}. Targets remain full."""
  return await LexicalRetrievalManager.retrieve_targets(
    body.query, body.limit, filters=body.filters, compact=compact
  )


@ROUTER.post("/retrieval/semantic", tags=["retrieval"])
async def retrieve_semantic(
  body: SemanticRetrievalRequest, route_to_peer: PeerRef | None = None
) -> SemanticRetrievalResult:
  with peer_errors(SemanticRetrievalManager.peer_call, route_to_peer):
    return await SemanticRetrievalManager.retrieve(
      body.query, body.profile, body.options, route_to_peer=route_to_peer
    )


# core.semantic_retrieval.v1 consumers require the original endpoint names.
class PeerRelationV1(pydantic.BaseModel):
  id: int | None
  from_block_id: int = pydantic.Field(serialization_alias="from_")
  to_block_id: int = pydantic.Field(serialization_alias="to_")
  content: str
  updated_at: datetime


class PeerRelationMatchV1(pydantic.BaseModel):
  type: typing.Literal["relation"]
  entity: PeerRelationV1
  score: float = pydantic.Field(ge=-1, le=1)


class PeerSemanticResultV1(pydantic.BaseModel):
  profile: int
  metric: typing.Literal["cosine"]
  matches: tuple[
    typing.Annotated[
      BlockSemanticRetrievalMatch | PeerRelationMatchV1,
      pydantic.Field(discriminator="type"),
    ],
    ...,
  ]


@ROUTER.post(
  SEMANTIC.path,
  name="retrieve",
  tags=["semantic-retrieval"],
  response_model=PeerSemanticResultV1,
)
async def semantic_local(body: SemanticRetrievalRequest) -> SemanticRetrievalResult:
  return await retrieve_semantic(body)


@ROUTER.get("/embedding-profiles", tags=["retrieval"])
async def list_embedding_profiles(
  limit: int | None = fastapi.Query(None, gt=0), cursor: int | None = None
) -> dict[str, typing.Any]:
  rows, next_cursor = await SemanticRetrievalManager.list_profiles(
    limit=limit, cursor=cursor
  )
  return {"profiles": rows, "next_cursor": next_cursor}


@ROUTER.get("/embedding-profiles/{profile_id}", tags=["retrieval"])
async def get_embedding_profile(profile_id: int) -> EmbeddingProfileModel:
  result = await SemanticRetrievalManager.get_profile(profile_id)
  if result is None:
    raise fastapi.HTTPException(404, f"Embedding profile {profile_id} not found")
  return result
