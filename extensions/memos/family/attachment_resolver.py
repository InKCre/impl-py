from app.business.info_base.services import BlockService
from app.business.info_base.resolver import Resolver, ResolverManager, TextProjectionContext
from app.business.info_base.resolver.label import format_label

from .graph import (
  ATTACHMENT_FILE_ORIGIN,
  ATTACHMENT_RELATION_PREFIX,
  ATTACHMENT_RESOLVER,
  CONTENT_RELATION,
  MemoRead,
)
from .schema import CanonicalAttachment, SolvedAttachment


class AttachmentResolver(
  Resolver[SolvedAttachment, bytes],
  rso_type=ATTACHMENT_RESOLVER,
):
  _page: MemoRead | None = None

  def __post_init__(self, raw_content: bytes | None = None) -> None:
    self._canonical = CanonicalAttachment.from_block_content(self._block.content)

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SolvedAttachment:
    del materialize_missing
    if refresh:
      self._canonical = CanonicalAttachment.from_block_content(self._block.content)
    page, self._page = self._page, None
    relations = (
      page.relations[self.block_id] if page else await self.get_relations(refresh=refresh)
    )
    owners = [
      edge.from_block_id
      for edge in relations
      if edge.to_block_id == self.block_id
      and edge.content.startswith(ATTACHMENT_RELATION_PREFIX)
    ]
    targets = [
      edge.to_block_id
      for edge in relations
      if edge.from_block_id == self.block_id and edge.content == CONTENT_RELATION
    ]
    if len(owners) > 1:
      raise ValueError(f"Attachment attachments/{self.block_id} has multiple owners")
    if len(targets) != 1:
      raise ValueError(
        f"Attachment attachments/{self.block_id} must have exactly one content relation"
      )
    target = targets[0]
    content_block = page.blocks.get(target) if page else await BlockService.get(target)
    if content_block is None:
      raise ValueError(f"Attachment content block {target} does not exist")
    metadata = content_block.file_metadata
    if metadata is not None and metadata.origin != ATTACHMENT_FILE_ORIGIN:
      raise ValueError(f"Attachment content block {target} belongs to another source")
    ResolverManager.get(content_block)
    return SolvedAttachment(
      block_id=self.block_id,
      content_block_id=target,
      canonical=self._canonical,
      owner_memo_id=owners[0] if owners else None,
    )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context, materialize_missing
    if refresh:
      self._canonical = CanonicalAttachment.from_block_content(self._block.content)
    return self._canonical.filename

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label("memo attachment", await self.get_text(refresh=refresh))


__all__ = ["AttachmentResolver"]
