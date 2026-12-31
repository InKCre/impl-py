from collections.abc import Callable
from typing import Literal, Protocol

from inkcre_core.business.ai import AIManager
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_read_uow, graph_uow
from inkcre_core.schemas.ai import AudioContentPart, ImageContentPart
from inkcre_core.schemas.info_base import BlockForm, BlockModel, RelationModel, row_id

from .main import Resolver, ResolverManager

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


async def _latest(
  uow: GraphUnitOfWork,
  block_id: int,
  content: str,
  revision_prefix: str | None = None,
  valid_revision: Callable[[str], bool] | None = None,
) -> tuple[RelationModel, BlockModel] | None:
  children = await uow.relations.get_outgoing_blocks(
    (block_id,), revision_prefix or content, include_prefixed=revision_prefix is not None
  )
  return max(
    (
      (edge, child)
      for edge, child in children
      if child.resolver == "core.text.v1"
      and (child.storage is not None or child.content.strip())
      and (valid_revision is None or valid_revision(edge.content))
    ),
    key=lambda pair: pair[0].id or 0,
    default=None,
  )


async def materialize_text_child(  # noqa: PLR0913
  block: BlockModel,
  content: str,
  text: str,
  *,
  refresh: bool,
  previous: tuple[BlockModel, str] | None = None,
  revision_prefix: str | None = None,
  valid_revision: Callable[[str], bool] | None = None,
) -> bool:
  """Keep or append a text revision only while its parent is current."""
  block_id = block.id
  assert block_id is not None
  async with graph_uow() as uow:
    parent = await uow.blocks.get(block_id, lock=True)
    if parent is None or parent.updated_at != block.updated_at:
      return False
    latest = await _latest(uow, block_id, content, revision_prefix, valid_revision)
    if latest is not None and not refresh:
      return True
    if latest is not None and latest[0].content == content:
      _, child = latest
      if child.storage is None and child.content.strip() == text:
        return True
      # Reuse hydrated text only when its storage pointer is still current.
      if previous is not None and previous[1] == text:
        old = previous[0]
        if (child.id, child.storage, child.content) == (old.id, old.storage, old.content):
          return True
    child = await uow.blocks.create(BlockForm(resolver="core.text.v1", content=text))
    await uow.relations.create(block_id, row_id(child), content)
    return True


class _Media(Protocol):
  async def content_part(
    self, resolver: Resolver
  ) -> ImageContentPart | AudioContentPart | None: ...


async def read_media_text[T: _Media](
  resolver: Resolver[T, bytes],
  role: Literal["text", "transcript"],
  model: int | None,
  *,
  refresh: bool,
) -> str | None:
  """Read saved text first. Only an explicit request supplies an extraction model."""

  async def saved() -> tuple[BlockModel, str] | None:
    async with graph_read_uow() as uow:
      latest = await _latest(uow, resolver.block_id, role)
    if latest is None:
      return None
    _, child = latest
    value = await ResolverManager.get(child).get_text(materialize_missing=False)
    return (child, value) if value else None

  previous = await saved()
  if model is None or (previous is not None and not refresh):
    return previous[1] if previous is not None else None
  solved = await resolver.get_solved_content(refresh=refresh)
  part = await solved.content_part(resolver)
  if part is None:
    return previous[1] if previous is not None else None
  # Another Peer may have finished while the original was downloading.
  if not refresh and (current := await saved()):
    return current[1]
  if part.type == "image":
    text = clean_ocr_text((await AIManager.ocr(model, part)).text)
  else:
    result = await AIManager.transcribe(model, part)
    text = result.text.strip() or "\n".join(
      segment.text.strip() for segment in result.segments if segment.text.strip()
    )
  if text and await materialize_text_child(
    resolver._block, role, text, refresh=refresh, previous=previous
  ):
    # A concurrent writer may have supplied the selected revision.
    previous = await saved()
  return previous[1] if previous is not None else None
