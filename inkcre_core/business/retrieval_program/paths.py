"""Follow an exact sequence of directed relation labels within one graph snapshot."""

from dataclasses import dataclass

from inkcre_core.business.graph_retrieval.propagation import Edge
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection
from inkcre_core.schemas.retrieval_program import limit_error


@dataclass
class Witness:
  edges: tuple[Edge, ...]
  walks: int


async def match_paths(
  start: int, steps: list[tuple[GraphDirection, str]], budget: int
) -> tuple[dict[int, Witness], int]:
  """Return one proof per endpoint in discovery order and the remaining edge budget."""
  layer = {start: Witness((), 1)}
  async with graph_uow(repeatable_read=True) as uow:
    for index, (direction, label) in enumerate(steps):
      rows = await uow.relations.read_incident_edges(
        list(layer),
        direction=direction,
        contents=(label,),
        disabled_contents=(),
        limit=budget + 1,
      )
      if len(rows) > budget:
        raise limit_error("graph_edges", "Graph edge budget reached")
      budget -= len(rows)
      following: dict[int, Witness] = {}
      for node, identity, source, target, content in rows:
        prefix = layer[node]
        neighbor = target if node == source else source
        # At a fixed step, all walks to a node admit the same suffixes. The
        # first prefix in frontier/edge-ID order is the smallest proof.
        if neighbor in following:
          following[neighbor].walks += prefix.walks
        else:
          edge = Edge(identity, neighbor, content, "out" if node == source else "in")
          following[neighbor] = Witness((*prefix.edges, edge), prefix.walks)
      layer = following
      if not layer:
        if index == 0 and await uow.blocks.get(start) is None:
          raise ValueError("Start block no longer exists")
        break
  return layer, budget
