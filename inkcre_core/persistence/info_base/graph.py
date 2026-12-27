"""Parameterized graph reads. Only statement shapes are cached, never graph data."""

from collections.abc import Callable, Collection
from functools import cache
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased
from sqlmodel import col

from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.query import POSTGRES_INT_MAX

BLOCK_ID = col(BlockModel.id)
BLOCK_RESOLVER = col(BlockModel.resolver)
BLOCK_STORAGE = col(BlockModel.storage)
RELATION_ID = col(RelationModel.id)
FROM_BLOCK = col(RelationModel.from_block_id)
TO_BLOCK = col(RelationModel.to_block_id)
RELATION_CONTENT = col(RelationModel.content)
_CONTENTS = sa.bindparam("contents", expanding=True)
_EDGE_LIMIT = sa.bindparam("edge_limit", type_=sa.BigInteger)

# A single array parameter preserves caller order at every frontier width.
_FRONTIER = (
  sa.func.unnest(sa.bindparam("block_ids", type_=ARRAY(sa.Integer)))
  .table_valued("block_id", with_ordinality="position")
  .render_derived()
)


def endpoints(*, outgoing: bool):
  """Return the anchor and neighbor columns for one edge direction."""
  return (FROM_BLOCK, TO_BLOCK) if outgoing else (TO_BLOCK, FROM_BLOCK)


type RelationEndpoint = Literal["from", "to", "both"]
type BlockPosition = tuple[int, int | None]


def endpoint_page(
  matches: Callable[[sa.SQLColumnExpression[int | None]], sa.ColumnElement[bool]],
  endpoint: RelationEndpoint,
  contents: Collection[str] | sa.BindParameter | None,
  cursor: int | sa.ColumnElement[int] | None,
  limit: int | sa.BindParameter,
):
  """Limit both index scans before merging. UNION counts a self-loop once."""
  page = sa.select(RelationModel).order_by(RELATION_ID.desc()).limit(limit)
  if contents is not None:
    page = page.where(RELATION_CONTENT.in_(contents))
  if cursor is not None:
    page = page.where(RELATION_ID < cursor)
  outgoing = page.where(matches(FROM_BLOCK))
  incoming = page.where(matches(TO_BLOCK))
  if endpoint == "both":
    return outgoing.union(incoming).order_by(RELATION_ID.desc()).limit(limit)
  return outgoing if endpoint == "from" else incoming


@cache
def neighborhood_query(endpoint: RelationEndpoint, filtered: bool):
  """Each ID and its cursor define an independent index scan."""
  roots = (
    sa.func.unnest(
      sa.bindparam("block_ids", type_=ARRAY(sa.Integer)),
      sa.bindparam("cursors", type_=ARRAY(sa.BigInteger)),
    )
    .table_valued("block", "before")
    .render_derived()
  )
  # The first page starts above every serial ID.
  edges = endpoint_page(
    lambda col: col == roots.c.block,
    endpoint,
    _CONTENTS if filtered else None,
    sa.func.coalesce(roots.c.before, POSTGRES_INT_MAX + 1),
    _EDGE_LIMIT,
  ).lateral()
  return (
    sa.select(roots.c.block, roots.c.before, aliased(RelationModel, edges))
    .select_from(roots.join(edges, sa.true()))
    .order_by(edges.c.id.desc())
  )


@cache
def path_neighbors_query(endpoint: Literal["from", "to"], filtered: bool):
  """Keep the newest matching proof per neighbor across an equal-depth frontier."""
  current, neighbor = endpoints(outgoing=endpoint == "from")
  proofs = sa.select(RelationModel).where(
    current.in_(sa.bindparam("block_ids", expanding=True)),
    neighbor.is_not(None),
  )
  if filtered:
    proofs = proofs.where(RELATION_CONTENT.in_(_CONTENTS))
  # Collapse parallel edges before limiting, then restore discovery order for ties.
  neighbors = (
    proofs.distinct(neighbor)
    .order_by(neighbor, RELATION_ID.desc())
    .limit(sa.bindparam("neighbor_limit"))
    .subquery()
  )
  return sa.select(aliased(RelationModel, neighbors)).order_by(neighbors.c.id.desc())


@cache
def component_edges_query():
  """Visit outgoing then incoming edges, newest first on each side."""
  sides = []
  for side, (current, neighbor) in enumerate(
    ((FROM_BLOCK, TO_BLOCK), (TO_BLOCK, FROM_BLOCK))
  ):
    sides.append(
      sa.select(RelationModel, sa.literal(side).label("side"))
      .where(
        current == _FRONTIER.c.block_id,
        neighbor.is_not(None),
        RELATION_CONTENT.in_(_CONTENTS),
      )
      .order_by(RELATION_ID.desc())
      .limit(_EDGE_LIMIT)
    )
  # UNION ALL preserves both incidences of a self-loop in the scan budget.
  incident = sa.union_all(*sides).lateral("incident")
  return (
    sa.select(_FRONTIER.c.block_id, aliased(RelationModel, incident))
    .select_from(_FRONTIER.join(incident, sa.true()))
    .order_by(_FRONTIER.c.position, incident.c.side, incident.c.id.desc())
    .limit(_EDGE_LIMIT)
  )


@cache
def incident_edges_query(
  direction: GraphDirection, *, filtered: bool, excluding: bool, resume: bool = False
):
  """Preserve parallel edges in ascending ID order, without self-loops."""
  block = _FRONTIER.c.block_id
  endpoints = []
  if direction != "in":
    endpoints.append(FROM_BLOCK == block)
  if direction != "out":
    endpoints.append(TO_BLOCK == block)
  edges = sa.select(RELATION_ID, FROM_BLOCK, TO_BLOCK, RELATION_CONTENT).where(
    sa.or_(*endpoints), FROM_BLOCK != TO_BLOCK
  )
  if resume:
    edges = edges.where(RELATION_ID > sa.bindparam("after_edge"))
  if filtered:
    edges = edges.where(RELATION_CONTENT.in_(_CONTENTS))
  if excluding:
    disabled = sa.bindparam("disabled_contents", expanding=True)
    edges = edges.where(RELATION_CONTENT.not_in(disabled))
  incident = edges.order_by(RELATION_ID).limit(_EDGE_LIMIT).lateral("incident")
  return (
    sa.select(block, incident)
    .select_from(_FRONTIER.join(incident, sa.true()))
    .order_by(_FRONTIER.c.position, incident.c.id)
    .limit(_EDGE_LIMIT)
  )
