import logging
from typing import TYPE_CHECKING

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.ai import SystemMessage, UserContentPart, UserMessage

if TYPE_CHECKING:
  from inkcre_core.persistence.info_base.uow import GraphUnitOfWork


logger = logging.getLogger(__name__)


async def generate_faithful_text(
  *,
  model: int,
  instruction: str,
  media: UserContentPart,
) -> str | None:
  """Ask one exact configured Model for source-faithful text, without graph access."""
  response = await AIManager.chat(
    model,
    (
      SystemMessage(content=instruction),
      UserMessage(content=(media,)),
    ),
  )
  text = (response.content or "").strip()
  return text or None


async def latest_text_child(
  block_id: int, role: str, uow: "GraphUnitOfWork"
) -> "BlockModel | None":
  children = await uow.relations.get_outgoing_blocks((block_id,), role)
  latest = max(
    ((link.id or 0, block) for link, block in children if block.resolver == "core.text.v1"),
    key=lambda pair: pair[0],
    default=None,
  )
  return latest[1] if latest is not None else None


async def materialize_text_child(
  block: BlockModel,
  role: str,
  text: str,
  *,
  refresh: bool = False,
  previous: tuple["BlockModel", str | None] | None = None,
) -> "BlockModel | None":
  """Write one role in a short transaction or return the retained child."""
  from inkcre_core.schemas.info_base.main import (
    GraphBlockForm,
    GraphForm,
    GraphRelationForm,
  )

  from inkcre_core.business.info_base.commands import persist_graph
  from inkcre_core.persistence.info_base.uow import graph_uow

  block_id = block.id
  assert block_id is not None
  async with graph_uow() as uow:
    parent = await uow.blocks.get(block_id, lock=True)
    if parent is None or parent.updated_at != block.updated_at:
      return None
    latest = await latest_text_child(block_id, role, uow)
    if latest is not None:
      if not refresh:
        return latest
      if (latest.storage is None and latest.content.strip() == text) or (
        previous is not None
        and (latest.id, latest.storage, latest.content)
        == (previous[0].id, previous[0].storage, previous[0].content)
        and previous[1] == text
      ):
        return latest
    result = await persist_graph(
      GraphForm(
        blocks=(GraphBlockForm(id=-1, resolver="core.text.v1", content=text),),
        relations=(GraphRelationForm(from_=block_id, to_=-1, content=role),),
      ),
      uow,
    )
    return await uow.blocks.get(result.blocks[0].id)


async def try_materialize_model_text(
  *,
  block: BlockModel,
  role: str,
  model: int,
  instruction: str,
  media: UserContentPart,
) -> None:
  """Keep one unavailable derivation shallow while preserving diagnostic evidence."""
  from inkcre_core.business.info_base.commands import get_related_block

  block_id = block.id
  assert block_id is not None
  if await get_related_block(block_id, content=role) is not None:
    return
  try:
    text = await generate_faithful_text(
      model=model,
      instruction=instruction,
      media=media,
    )
    if text is not None:
      await materialize_text_child(block, role, text)
  except Exception:
    logger.warning(
      "Resolver text materialization unavailable",
      exc_info=True,
      extra={"block": block_id, "role": role, "model": model},
    )
