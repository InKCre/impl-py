from collections.abc import Callable
from typing import Literal, Protocol

from inkcre_core.business.ai import AIManager
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import AudioContentPart, ImageContentPart
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel

from .main import Resolver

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
    children = await uow.relations.get_outgoing_blocks(
      (block_id,), revision_prefix or content, include_prefixed=revision_prefix is not None
    )
    latest = max(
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
    assert child.id is not None
    await uow.relations.create(block_id, child.id, content)
    return True


class _Media(Protocol):
  async def content_part(
    self, resolver: Resolver
  ) -> ImageContentPart | AudioContentPart | None: ...


async def materialize_media_text[T: _Media](
  resolver: Resolver[T, bytes],
  role: Literal["text", "transcript"],
  model: int,
  *,
  refresh: bool,
) -> None:
  """Avoid fetching media for existing text, and avoid billing for a concurrent result."""
  block_id = resolver.block_id
  if not refresh and not await RelationService.missing_targets(block_id, {role}):
    return
  solved = await resolver.get_solved_content(materialize_missing=False)
  part = await solved.content_part(resolver)
  if part is not None:
    await try_materialize_text(resolver._block, model, part, refresh=refresh)


async def try_materialize_text(
  block: BlockModel, model: int, part: ImageContentPart | AudioContentPart, *, refresh: bool
) -> None:
  """Extract media text without failing lexical projection on provider errors."""
  block_id = block.id
  assert block_id is not None
  role, operation = (
    ("text", "OCR") if part.type == "image" else ("transcript", "transcription")
  )
  # Another worker may have written text while we fetched the media.
  if not refresh and not await RelationService.missing_targets(block_id, {role}):
    return
  try:
    if part.type == "image":
      text = clean_ocr_text((await AIManager.ocr(model, part)).text)
    else:
      result = await AIManager.transcribe(model, part)
      text = result.text.strip() or "\n".join(
        segment.text.strip() for segment in result.segments if segment.text.strip()
      )
    if text:
      await materialize_text_child(block, role, text, refresh=refresh)
  except Exception:
    logger.warning(
      f"Resolver {operation} materialization unavailable",
      exc_info=True,
      extra={"block": block_id, "role": role, "model": model},
    )
