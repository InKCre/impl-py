"""Parameterized graph reads. Only statement shapes are cached, never graph data."""

from collections.abc import Callable
from functools import cache
from typing import Literal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased
from sqlmodel import col

from inkcre_core.persistence.repository import in_text
from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.query import POSTGRES_INT_MAX, POSTGRES_INT_MIN

BLOCK_ID = col(BlockModel.id)
BLOCK_CONTENT = col(BlockModel.content)
BLOCK_RESOLVER = col(BlockModel.resolver)
BLOCK_STORAGE = col(BlockModel.storage)
RELATION_ID = col(RelationModel.id)
FROM_BLOCK = col(RelationModel.from_block_id)
TO_BLOCK = col(RelationModel.to_block_id)
RELATION_CONTENT = col(RelationModel.content)
_BLOCK_IDS = sa.bindparam("block_ids", type_=ARRAY(sa.Integer))
_CONTENTS = sa.bindparam("contents", type_=ARRAY(sa.Text))
# NULL means unrestricted. An explicitly empty allowlist matches no edge.
_ALLOWED = _CONTENTS.is_(None) | in_text(RELATION_CONTENT, _CONTENTS)
_EDGE_LIMIT = sa.bindparam("edge_limit", type_=sa.BigInteger)

# A single array parameter preserves caller order at every frontier width.
_FRONTIER = (
  sa.func.unnest(_BLOCK_IDS)
  .table_valued("block_id", with_ordinality="position")
  .render_derived()
)


def endpoints(*, outgoing: bool):
  """Return the anchor and neighbor columns for one edge direction."""
  return (FROM_BLOCK, TO_BLOCK) if outgoing else (TO_BLOCK, FROM_BLOCK)


type RelationEndpoint = Literal["from", "to", "both"]
type BlockPosition = tuple[int, int | None]


def incident_to(
  block: int | sa.SQLColumnExpression[object], *, incoming: bool, outgoing: bool
) -> sa.ColumnElement[bool]:
  return sa.or_(
    TO_BLOCK == block if incoming else sa.false(),
    FROM_BLOCK == block if outgoing else sa.false(),
  )


def endpoint_page(
  matches: Callable[[sa.SQLColumnExpression[int | None]], sa.ColumnElement[bool]],
  endpoint: RelationEndpoint,
  allowed: sa.ColumnElement[bool] | None,
  cursor: int | sa.ColumnElement[int] | None,
  limit: int | sa.BindParameter,
):
  """Limit both index scans before merging. UNION counts a self-loop once."""
  page = sa.select(RelationModel).order_by(RELATION_ID.desc()).limit(limit)
  if allowed is not None:
    page = page.where(allowed)
  if cursor is not None:
    page = page.where(RELATION_ID < cursor)
  outgoing = page.where(matches(FROM_BLOCK))
  incoming = page.where(matches(TO_BLOCK))
  if endpoint == "both":
    return outgoing.union(incoming).order_by(RELATION_ID.desc()).limit(limit)
  return outgoing if endpoint == "from" else incoming


@cache
def neighborhood_query(endpoint: RelationEndpoint):
  """Each ID and its cursor define an independent index scan."""
  roots = (
    sa.func.unnest(
      _BLOCK_IDS,
      sa.bindparam("cursors", type_=ARRAY(sa.BigInteger)),
    )
    .table_valued("block", "before")
    .render_derived()
  )
  # The first page starts above every serial ID.
  edges = endpoint_page(
    lambda col: col == roots.c.block,
    endpoint,
    _ALLOWED,
    sa.func.coalesce(roots.c.before, POSTGRES_INT_MAX + 1),
    _EDGE_LIMIT,
  ).lateral()
  return (
    sa.select(roots.c.block, roots.c.before, aliased(RelationModel, edges))
    .select_from(roots.join(edges, sa.true()))
    .order_by(edges.c.id.desc())
  )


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
        _ALLOWED,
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
def incident_edges_query(direction: GraphDirection):
  """Preserve parallel edges in ascending ID order, without self-loops."""
  block = _FRONTIER.c.block_id
  after = sa.bindparam("after_edge", type_=sa.BigInteger)
  disabled = sa.bindparam("disabled_contents", type_=ARRAY(sa.Text))
  edges = sa.select(RELATION_ID, FROM_BLOCK, TO_BLOCK, RELATION_CONTENT).where(
    incident_to(block, incoming=direction != "out", outgoing=direction != "in"),
    FROM_BLOCK != TO_BLOCK,
    RELATION_ID > sa.func.coalesce(after, POSTGRES_INT_MIN - 1),
    _ALLOWED,
    RELATION_CONTENT.not_in(sa.select(sa.func.unnest(disabled))),
  )
  incident = edges.order_by(RELATION_ID).limit(_EDGE_LIMIT).lateral("incident")
  return (
    sa.select(block, incident)
    .select_from(_FRONTIER.join(incident, sa.true()))
    .order_by(_FRONTIER.c.position, incident.c.id)
    .limit(_EDGE_LIMIT)
  )
