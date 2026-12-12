from __future__ import annotations

import typing
from collections import deque
from graphlib import CycleError, TopologicalSorter

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import Resolver
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.graph_navigation_retrieval import GraphModel
from inkcre_core.schemas.info_base.block import BlockID
from inkcre_core.schemas.info_base.relation import RelationID, RelationModel
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  RelationWriteResult,
  SupersessionLineage,
)

from ._shared import (
  Exploration,
  fetchsert_relation,
  has_directed_path,
  recent_relation_endpoint_ids,
  relation_result,
  require_distinct_blocks,
)

SUPERSEDES_RELATION = "supersedes"
EDITED_RELATION = "edited"
SUPERSESSION_BEHAVIOR = "core.organization.behavior.supersession.v1"
SUPERSESSION_CONFIG_KEY = "core.organization.supersession"
SUPERSESSION_CONFIG_SCHEMA = "core.organization.supersession.config.v1"

DeploymentConfigManager.register_schema(
  SUPERSESSION_CONFIG_SCHEMA,
  BehaviorAgentConfig,
  keys=(SUPERSESSION_CONFIG_KEY,),
)


class SupersessionBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=SUPERSESSION_BEHAVIOR,
):
  config_key = SUPERSESSION_CONFIG_KEY
  label = "organization behavior: supersession"
  request = "Determine only well-supported scoped supersession relations."
  organization_description = (
    "Relate a semantic successor that fully replaces one predecessor in scope."
  )
  judgment_contract = (
    "Both endpoints are complete addressable information units.",
    "They continue the same referent and evolvable subject.",
    "The successor covers the predecessor's complete applicable scope.",
    "Semantic order, not collection time, identifies successor and predecessor.",
    "The successor has authority for this subject and scope.",
    "Continuing to use the predecessor as current would be wrong.",
  )

  @classmethod
  async def record_supersession(
    cls,
    successor_block_id: BlockID,
    predecessor_block_id: BlockID,
  ) -> RelationWriteResult:
    async with graph_uow() as uow:
      await require_distinct_blocks(successor_block_id, predecessor_block_id, uow)
      if await has_directed_path(
        predecessor_block_id,
        successor_block_id,
        SUPERSEDES_RELATION,
        uow,
      ):
        raise ValueError(
          f"Cannot supersede: an existing supersedes path runs from predecessor "
          f"{predecessor_block_id} to successor {successor_block_id}"
        )
      relation, created = await fetchsert_relation(
        successor_block_id,
        predecessor_block_id,
        SUPERSEDES_RELATION,
        uow,
      )
      return relation_result(relation, created)

  async def read_lineage(
    self,
    focal_block_id: BlockID,
    *,
    max_explored_blocks: int = 1000,
    max_explored_relations: int = 10000,
  ) -> SupersessionLineage:
    """Read supersedes history; incomplete or cyclic graphs have no current frontier."""
    if max_explored_blocks < 1 or max_explored_relations < 1:
      raise ValueError("exploration bounds must be positive")
    return await self._read_lineage(
      focal_block_id,
      max_explored_blocks=max_explored_blocks,
      max_explored_relations=max_explored_relations,
    )

  async def _read_lineage(
    self,
    focal_block_id: BlockID,
    *,
    max_explored_blocks: int,
    max_explored_relations: int,
  ) -> SupersessionLineage:
    async with graph_uow() as uow:
      if (await uow.blocks.get(focal_block_id)) is None:
        raise ValueError("Focal Block does not exist")
      visited = {focal_block_id}
      frontier = deque((focal_block_id,))
      relations: dict[RelationID, RelationModel] = {}
      scanned = 0
      truncated = False
      while frontier and not truncated:
        current = frontier.popleft()
        for endpoint in ("from", "to"):
          cursor: RelationID | None = None
          while not truncated:
            remaining = max_explored_relations - scanned
            if remaining == 0:
              truncated = True
              break
            requested = min(200, remaining + 1)
            page = await uow.relations.get_endpoint_page(
              (current,),
              endpoint=typing.cast(typing.Literal["from", "to"], endpoint),
              contents=(SUPERSEDES_RELATION,),
              cursor=cursor,
              limit=requested,
            )
            if len(page) > remaining:
              page = page[:remaining]
              truncated = True
            scanned += len(page)
            for relation in page:
              if relation.id is None:
                continue
              relations[relation.id] = relation
              neighbor = relation.to_ if relation.from_ == current else relation.from_
              if neighbor in visited:
                continue
              if len(visited) >= max_explored_blocks:
                truncated = True
                break
              visited.add(neighbor)
              frontier.append(neighbor)
            if truncated or len(page) < requested:
              break
            cursor = typing.cast(RelationID, page[-1].id)

      cycle_detected = self._cycle_detected(visited, tuple(relations.values()))
      incoming = {relation.to_ for relation in relations.values()}
      current_block_ids = (
        ()
        if truncated or cycle_detected
        else tuple(sorted(block_id for block_id in visited if block_id not in incoming))
      )
      blocks = await uow.blocks.get_many(visited)
      existing = {block.id for block in blocks}
      closed_relations = tuple(
        relation
        for relation in relations.values()
        if relation.from_ in existing and relation.to_ in existing
      )
    return SupersessionLineage(
      graph=GraphModel(blocks=blocks, relations=closed_relations),
      current_block_ids=current_block_ids,
      truncated=truncated,
      cycle_detected=cycle_detected,
    )

  @staticmethod
  def _cycle_detected(
    blocks: typing.Collection[BlockID],
    relations: typing.Collection[RelationModel],
  ) -> bool:
    sorter: TopologicalSorter[BlockID] = TopologicalSorter()
    for block_id in blocks:
      sorter.add(block_id)
    for relation in relations:
      sorter.add(relation.to_, relation.from_)
    try:
      sorter.prepare()
    except CycleError:
      return True
    return False

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...]:
    return await recent_relation_endpoint_ids(limit, contents=(EDITED_RELATION,))
