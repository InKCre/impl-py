import typing

import pydantic

from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.info_base.relation import RelationID
from inkcre_core.schemas.info_base.main import BlockRow, RelationRow


GraphDirection: typing.TypeAlias = typing.Literal["in", "out", "both"]

DEFAULT_NEIGHBORHOOD_LIMIT = 20
MAX_NEIGHBORHOOD_LIMIT = 100
DEFAULT_MAX_HOPS = 4
MAX_MAX_HOPS = 8
DEFAULT_MAX_EXPLORED_BLOCKS = 1000
MAX_MAX_EXPLORED_BLOCKS = 10000
DEFAULT_MAX_EXPLORED_RELATIONS = 10000

NeighborhoodLimit = typing.Annotated[int, pydantic.Field(ge=1, le=MAX_NEIGHBORHOOD_LIMIT)]
PathHops = typing.Annotated[int, pydantic.Field(ge=0, le=MAX_MAX_HOPS)]
PathBlockLimit = typing.Annotated[int, pydantic.Field(ge=1, le=MAX_MAX_EXPLORED_BLOCKS)]


class GraphPathForm(pydantic.BaseModel, extra="forbid"):
  from_block_id: BlockID
  to_block_id: BlockID
  direction: GraphDirection = "both"
  contents: tuple[str, ...] = ()
  max_hops: PathHops = DEFAULT_MAX_HOPS
  max_explored_blocks: PathBlockLimit = DEFAULT_MAX_EXPLORED_BLOCKS


class GraphComponentsForm(pydantic.BaseModel, extra="forbid"):
  seed_block_ids: tuple[BlockID, ...]
  contents: tuple[str, ...] = pydantic.Field(min_length=1)
  max_explored_blocks: int = pydantic.Field(DEFAULT_MAX_EXPLORED_BLOCKS, ge=1)
  max_explored_relations: int = pydantic.Field(DEFAULT_MAX_EXPLORED_RELATIONS, ge=1)


class GraphModel(pydantic.BaseModel, extra="forbid", frozen=True):
  """Endpoint-closed persisted graph read model."""

  blocks: tuple[BlockRow, ...]
  relations: tuple[RelationRow, ...]


class BlockNeighborhood(pydantic.BaseModel, extra="forbid", frozen=True):
  focal_block: BlockID
  graph: GraphModel
  next_cursor: RelationID | None = None


class RelationNeighborhood(pydantic.BaseModel, extra="forbid", frozen=True):
  focal_relation: RelationID
  graph: GraphModel


class ConnectedSeedComponent(pydantic.BaseModel, extra="forbid", frozen=True):
  """One observed undirected component containing one or more input seeds."""

  seed_block_ids: tuple[BlockID, ...]
  member_block_ids: tuple[BlockID, ...]


class ConnectedComponentsResult(pydantic.BaseModel, extra="forbid", frozen=True):
  """Bounded seed partition plus an endpoint-closed spanning proof."""

  components: tuple[ConnectedSeedComponent, ...]
  proof_graph: GraphModel
  missing_seed_block_ids: tuple[BlockID, ...]
  truncated: bool


class PathFound(pydantic.BaseModel, extra="forbid", frozen=True):
  status: typing.Literal["found"] = "found"
  graph: GraphModel
  block_path: tuple[BlockID, ...]
  relation_path: tuple[RelationID, ...]


class PathNotFound(pydantic.BaseModel, extra="forbid", frozen=True):
  status: typing.Literal["not_found"] = "not_found"


class PathLimitReached(pydantic.BaseModel, extra="forbid", frozen=True):
  status: typing.Literal["limit_reached"] = "limit_reached"


PathResult: typing.TypeAlias = typing.Annotated[
  PathFound | PathNotFound | PathLimitReached,
  pydantic.Field(discriminator="status"),
]
