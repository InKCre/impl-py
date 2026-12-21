import typing

import fastapi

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
  SemanticRetrievalRequest,
  SemanticRetrievalResult,
)

from .entities import relation_record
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


async def _semantic(
  body: SemanticRetrievalRequest, target: PeerRef | None = None
) -> SemanticRetrievalResult:
  with peer_errors(SemanticRetrievalManager.peer_call, target):
    return await SemanticRetrievalManager.retrieve(
      body.query, body.profile, body.options, route_to_peer=target
    )


@ROUTER.post(SEMANTIC.path, name="retrieve", tags=["semantic-retrieval"])
async def semantic_local(body: SemanticRetrievalRequest) -> SemanticRetrievalResult:
  return await _semantic(body)


@ROUTER.post("/retrieval/semantic", tags=["retrieval"])
async def retrieve_semantic(
  body: SemanticRetrievalRequest, route_to_peer: PeerRef | None = None
) -> dict[str, typing.Any]:
  result = await _semantic(body, route_to_peer)
  projected = result.model_dump(mode="json")
  for match, output in zip(result.matches, projected["matches"]):
    if match.type == "relation":
      output["entity"] = relation_record(match.entity)
  return projected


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
