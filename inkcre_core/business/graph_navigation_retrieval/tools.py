import typing

import pydantic

from inkcre_core.business.agent import AgentManager, ToolExecutionError
from inkcre_core.business.agent.projection import project_json
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.graph_navigation_retrieval import (
  DEFAULT_NEIGHBORHOOD_LIMIT,
  NeighborhoodLimit,
  GraphDirection,
  GraphComponentsForm,
  GraphPathForm,
)
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.info_base.relation import RelationID

from .main import GraphNavigationRetrievalManager, graph_components, graph_path


GET_ENTITY_NEIGHBORHOOD_TOOL = "get_entity_neighborhood"
FIND_PATH_TOOL = "find_path"
GET_CONNECTED_COMPONENTS_TOOL = "get_connected_components"


class BlockNeighborhoodInput(pydantic.BaseModel, extra="forbid", frozen=True):
  entity_type: typing.Literal["block"]
  entity_id: BlockID
  direction: GraphDirection = "both"
  contents: tuple[str, ...] = ()
  limit: NeighborhoodLimit = DEFAULT_NEIGHBORHOOD_LIMIT
  cursor: RelationID | None = None


class RelationNeighborhoodInput(pydantic.BaseModel, extra="forbid", frozen=True):
  entity_type: typing.Literal["relation"]
  entity_id: RelationID


class EntityNeighborhoodInput(
  pydantic.RootModel[
    typing.Annotated[
      BlockNeighborhoodInput | RelationNeighborhoodInput,
      pydantic.Field(discriminator="entity_type"),
    ]
  ]
):
  model_config = pydantic.ConfigDict(json_schema_extra={"type": "object"})

  @classmethod
  def model_json_schema(cls, *args, **kwargs) -> dict[str, typing.Any]:
    schema = super().model_json_schema(*args, **kwargs)
    properties = BlockNeighborhoodInput.model_json_schema(*args, **kwargs)["properties"]
    properties["entity_type"] = {"type": "string", "enum": ["block", "relation"]}
    schema["properties"] = properties
    return schema


class FindPathInput(GraphPathForm, frozen=True):
  pass


class ConnectedComponentsInput(GraphComponentsForm, frozen=True):
  pass


@AgentManager.tool(
  GET_ENTITY_NEIGHBORHOOD_TOOL,
  description=(
    "Read a Block's direct neighborhood or a Relation with its endpoints. "
    "Null may indicate an incorrect entity type."
  ),
)
async def get_entity_neighborhood(input: EntityNeighborhoodInput) -> JSONValue:
  request = input.root
  if request.entity_type == "block":
    result = await GraphNavigationRetrievalManager.get_block_neighborhood(
      request.entity_id,
      direction=request.direction,
      contents=request.contents,
      limit=request.limit,
      cursor=request.cursor,
    )
  else:
    result = await GraphNavigationRetrievalManager.get_relation_neighborhood(
      request.entity_id
    )
  return project_json(result)


@AgentManager.tool(
  FIND_PATH_TOOL,
  description="Find a bounded graph path; an exploration limit is not proof of absence.",
)
async def find_path(input: FindPathInput) -> JSONValue:
  return project_json(await graph_path(input))


@AgentManager.tool(
  GET_CONNECTED_COMPONENTS_TOOL,
  description=(
    "Partition seeds by bounded undirected reachability through exact Relation contents."
  ),
)
async def get_connected_components(input: ConnectedComponentsInput) -> JSONValue:
  try:
    result = await graph_components(input)
  except ValueError as error:
    raise ToolExecutionError(
      {"error": type(error).__name__, "message": str(error)}
    ) from error
  return project_json(result)
