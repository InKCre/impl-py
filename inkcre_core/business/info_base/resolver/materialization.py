from collections.abc import Callable
import logging
from typing import TYPE_CHECKING

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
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


async def _latest_text_child(
  block_id: int,
  content: str,
  uow: "GraphUnitOfWork",
  *,
  include_prefixed: bool,
  relation_filter: Callable[[str], bool] | None = None,
) -> tuple[RelationModel, BlockModel] | None:
  if include_prefixed:
    children = await uow.relations.get_outgoing_blocks(
      (block_id,), content, include_prefixed=True
    )
  else:
    children = await uow.relations.get_outgoing_blocks((block_id,), content)
  return max(
    (
      (link, block)
      for link, block in children
      if block.resolver == "core.text.v1"
      and (block.storage is not None or block.content.strip())
      and (relation_filter is None or relation_filter(link.content))
    ),
    key=lambda pair: pair[0].id or 0,
    default=None,
  )


async def materialize_text_child(  # noqa: PLR0913
  block: BlockModel,
  role: str,
  text: str,
  *,
  refresh: bool = False,
  relation_content: str | None = None,
  relation_prefix: str | None = None,
  relation_filter: Callable[[str], bool] | None = None,
  previous: tuple["BlockModel", str | None] | None = None,
) -> "BlockModel | None":
  """Write one text child or retain the latest matching child.

  A prefix groups revisions whose relation metadata can change between extractions.
  """
  content = role if relation_content is None else relation_content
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
    latest_pair = await _latest_text_child(
      block_id,
      relation_prefix or content,
      uow,
      include_prefixed=relation_prefix is not None,
      relation_filter=relation_filter,
    )
    if latest_pair is not None and not refresh:
      return latest_pair[1]
    if latest_pair is not None and latest_pair[0].content == content:
      _, latest = latest_pair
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
        relations=(GraphRelationForm(from_=block_id, to_=-1, content=content),),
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
  from inkcre_core.business.info_base.services import RelationService

  block_id = block.id
  assert block_id is not None
  # Storage I/O may have overlapped another Peer. Recheck before a paid call.
  if not await RelationService.missing_targets(block_id, {role}):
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
