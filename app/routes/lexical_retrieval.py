__all__ = ["PEER_INBOUND", "TARGETS_INBOUND", "ROUTER"]

from typing import Annotated

import fastapi

from inkcre_core.business.lexical_retrieval import (
  LEXICAL_RETRIEVAL_CAPABILITY,
  LexicalRetrievalManager,
)
from inkcre_core.business.peer import PeerHTTPInbound
from inkcre_core.schemas.lexical_retrieval import (
  LexicalRetrievalRequest,
  LexicalRetrievalResult,
  LexicalTargets,
  LexicalTargetsRequest,
)
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE


ROUTER = fastapi.APIRouter(tags=["lexical-retrieval"])
PEER_INBOUND = PeerHTTPInbound(
  capability=LEXICAL_RETRIEVAL_CAPABILITY,
  method="POST",
  path="/lexical-retrieval",
)


@ROUTER.post("/lexical-retrieval")
async def retrieve(body: LexicalRetrievalRequest) -> LexicalRetrievalResult:
  return await LexicalRetrievalManager.retrieve_local(
    body.query, body.limit, filters=body.filters, cursor=body.cursor
  )


TARGETS_INBOUND = PeerHTTPInbound(
  capability="core.feature_retrieval.lexical.targets.v1",
  method="POST",
  path="/lexical-retrieval/targets",
)


@ROUTER.post("/lexical-retrieval/targets")
async def retrieve_targets(
  body: LexicalTargetsRequest,
  compact: bool = False,
  matches_limit: Annotated[int, fastapi.Query(ge=1, le=SEARCH_PAGE_SIZE)] = 8,
) -> LexicalTargets:
  """With compact=true, only matches[].block becomes {id, resolver}. Targets remain full."""
  return await LexicalRetrievalManager.retrieve_targets(
    body.query,
    body.limit,
    filters=body.filters,
    compact=compact,
    matches_limit=matches_limit,
    evidence_for=body.evidence_for,
    window=body.window,
  )
