"""Move old iCalendar DESCRIPTION properties into their calendar resources."""

import argparse
import asyncio
from collections import Counter, defaultdict
import json

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col, select

from extensions.caldav.codec import PropertyValue, compose
from extensions.caldav.schema import CALENDAR, PROPERTY_PREFIX, GraphContent, PropertyLink
from inkcre_core.persistence.info_base.repository import BlockRepository, RelationRepository
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.source.main import SourceModel


async def migrate(session: AsyncSession, *, apply: bool) -> dict[str, int]:
  blocks = BlockRepository(session)
  relations = RelationRepository(session)
  await blocks.acquire_transaction_lock("extensions.caldav.v1")

  root_ids = tuple(
    await session.scalars(
      select(col(RelationModel.from_block_id))
      .join(BlockModel, col(BlockModel.id) == col(RelationModel.from_block_id))
      .where(
        col(BlockModel.resolver) == CALENDAR,
        col(RelationModel.content).startswith(PROPERTY_PREFIX, autoescape=True),
        col(RelationModel.content).contains('"DESCRIPTION"'),
      )
      .distinct()
    )
  )
  roots = await blocks.get_many(root_ids, lock=True)
  properties: dict[int, list[tuple[PropertyLink, int, int]]] = defaultdict(list)
  description_edges = []
  target_uses: Counter[int] = Counter()
  for edge in await relations.get_outgoing_many(
    root_ids, content_prefix=PROPERTY_PREFIX, lock=True
  ):
    link = PropertyLink.from_relation(edge.content)
    if link.name != "DESCRIPTION":
      continue
    if link.representation != "text" or edge.id is None:
      raise ValueError("Invalid legacy calendar description relation")
    properties[edge.from_block_id].append((link, edge.id, edge.to_block_id))
    description_edges.append(edge.id)
    target_uses[edge.to_block_id] += 1

  targets = {}
  for target in await blocks.get_many(tuple(target_uses), lock=True):
    if target.id is None or target.resolver != "core.text.v1" or target.storage is not None:
      raise ValueError("Invalid legacy calendar description Block")
    targets[target.id] = target.content

  exclusive = [target_id for target_id, uses in target_uses.items() if uses == 1]
  retirable = (
    set(
      await session.scalars(
        select(col(BlockModel.id)).where(
          col(BlockModel.id).in_(exclusive),
          ~select(col(RelationModel.id))
          .where(
            sqlalchemy.or_(
              col(RelationModel.from_block_id) == col(BlockModel.id),
              col(RelationModel.to_block_id) == col(BlockModel.id),
            ),
            col(RelationModel.id).not_in(description_edges),
          )
          .exists(),
          ~select(col(SourceModel.id))
          .where(col(SourceModel.block) == col(BlockModel.id))
          .exists(),
        )
      )
    )
    if exclusive
    else set()
  )

  replacements = []
  edge_ids = []
  value_ids = []
  for root in roots:
    assert root.id is not None
    descriptions = properties.get(root.id, [])
    linked_slots = {
      (link.component, link.alarm)
      for link, _, target_id in descriptions
      if target_id not in retirable
    }
    inline = []
    for link, edge_id, target_id in descriptions:
      if (link.component, link.alarm) not in linked_slots:
        inline.append(PropertyValue(link, targets[target_id]))
        edge_ids.append(edge_id)
        value_ids.append(target_id)
    if not inline:
      continue
    if root.resolver != CALENDAR or root.storage is not None:
      raise ValueError("Invalid calendar resource for description migration")
    content = GraphContent.model_validate_json(root.content)
    content.remainder = compose(content.remainder, inline)
    replacements.append((root, content.model_dump_json(exclude_none=True)))

  if apply:
    for root, content_json in replacements:
      root.content = content_json
    await blocks.save_many(root for root, _ in replacements)
    await relations.delete_many(edge_ids)
    if value_ids:
      await session.execute(
        sqlalchemy.delete(BlockModel).where(col(BlockModel.id).in_(value_ids))
      )

  return {
    "resources": len(replacements),
    "relations": len(edge_ids),
    "retirable_value_blocks": len(value_ids),
    "retained_linked_blocks": len(targets) - len(value_ids),
  }


async def main(*, apply: bool) -> None:
  from app.core import CORE

  try:
    async with CORE.sessions.begin() as session:
      result = await migrate(session, apply=apply)
    print(json.dumps({"applied": apply, **result}))
  finally:
    await CORE.engine.dispose()


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--apply", action="store_true", help="Apply the reported migration")
  asyncio.run(main(apply=parser.parse_args().apply))
