import logging

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.ai import SystemMessage, UserContentPart, UserMessage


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


async def materialize_text_child(block: BlockModel, role: str, text: str) -> None:
  """Best-effort idempotent graph write for one exact information role."""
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
    # The media may have changed or another Peer may have filled this role during I/O.
    parent = await uow.blocks.get(block_id, lock=True)
    if parent is None or parent.updated_at != block.updated_at:
      return
    if not await uow.relations.missing_targets(block_id, {role}):
      return
    await persist_graph(
      GraphForm(
        blocks=(GraphBlockForm(id=-1, resolver="core.text.v1", content=text),),
        relations=(GraphRelationForm(from_=block_id, to_=-1, content=role),),
      ),
      uow,
    )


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
