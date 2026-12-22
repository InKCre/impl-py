from collections.abc import Callable
from typing import TYPE_CHECKING

from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import AudioContentPart, ImageContentPart
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel

if TYPE_CHECKING:
  from inkcre_core.persistence.info_base.uow import GraphUnitOfWork


logger = DiagnosticLogger(__name__)
_EMPTY_OCR_SENTINELS = frozenset(
  {
    "no text",
    "no text found",
    "no text detected",
    "no visible text",
    "no_visible_text",
    "无文字",
    "未检测到文字",
  }
)


def clean_ocr_text(text: str) -> str | None:
  """Strip whitespace and filter sentinel replies indicating no visible text."""
  cleaned = text.strip()
  normalized = " ".join(cleaned.split()).casefold().strip(" .![]()")
  if not normalized or normalized in _EMPTY_OCR_SENTINELS:
    return None
  return cleaned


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
        relations=(
          GraphRelationForm(from_block_id=block_id, to_block_id=-1, content=content),
        ),
      ),
      uow,
    )
    return await uow.blocks.get(result.blocks[0].id)


async def try_materialize_ocr_text(
  *,
  block: BlockModel,
  model: int,
  image: ImageContentPart,
  refresh: bool = False,
) -> None:
  """Extract visible image text via canonical OCR without failing lexical projection."""
  from inkcre_core.business.info_base.services import RelationService

  block_id = block.id
  assert block_id is not None
  if not refresh and not await RelationService.missing_targets(block_id, {"text"}):
    return
  try:
    result = await AIManager.ocr(model, image)
    if text := clean_ocr_text(result.text):
      await materialize_text_child(block, "text", text, refresh=refresh)
  except Exception:
    logger.warning(
      "Resolver OCR materialization unavailable",
      exc_info=True,
      extra={"block": block_id, "role": "text", "model": model},
    )


async def try_materialize_transcript_text(
  *,
  block: BlockModel,
  model: int,
  audio: AudioContentPart,
  refresh: bool = False,
) -> None:
  """Transcribe audio via canonical transcription without failing lexical projection."""
  from inkcre_core.business.info_base.services import RelationService

  block_id = block.id
  assert block_id is not None
  if not refresh and not await RelationService.missing_targets(block_id, {"transcript"}):
    return
  try:
    result = await AIManager.transcribe(model, audio)
    text = result.text.strip() or "\n".join(
      segment.text.strip() for segment in result.segments if segment.text.strip()
    )
    if text:
      await materialize_text_child(block, "transcript", text, refresh=refresh)
  except Exception:
    logger.warning(
      "Resolver transcription materialization unavailable",
      exc_info=True,
      extra={"block": block_id, "role": "transcript", "model": model},
    )
