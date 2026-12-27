import fastapi

from inkcre_core.business.graph_retrieval.navigation import (
  GraphNavigationRetrievalManager,
  graph_path,
  graph_components,
)
from inkcre_core.schemas.graph_navigation_retrieval import (
  GraphDirection,
  BlockNeighborhood,
  RelationNeighborhood,
  DEFAULT_NEIGHBORHOOD_LIMIT,
  NeighborhoodLimit,
)

from .validation import found


ROUTER = fastapi.APIRouter(tags=["graph-navigation"])


@ROUTER.get("/blocks/{block_id}/neighborhood")
async def block_neighborhood(
  block_id: int,
  direction: GraphDirection = "both",
  contents: list[str] = fastapi.Query(default_factory=list),
  limit: NeighborhoodLimit = DEFAULT_NEIGHBORHOOD_LIMIT,
  cursor: int | None = None,
) -> BlockNeighborhood:
  result = await GraphNavigationRetrievalManager.get_block_neighborhood(
    block_id, direction=direction, contents=contents, limit=limit, cursor=cursor
  )
  return found(result, f"Block {block_id} not found")


@ROUTER.get("/relations/{relation_id}/neighborhood")
async def relation_neighborhood(relation_id: int) -> RelationNeighborhood:
  return found(
    await GraphNavigationRetrievalManager.get_relation_neighborhood(relation_id),
    f"Relation {relation_id} not found",
  )


ROUTER.post("/graph/path")(graph_path)
ROUTER.post("/graph/components")(graph_components)
