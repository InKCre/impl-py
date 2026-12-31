from app.persistence.info_base.uow import graph_uow
from app.business.info_base.resolver import Resolver, TextProjectionContext
from app.business.info_base.resolver.label import format_label

from .attachment import read_attachments
from .graph import ATTACHMENT_RESOLVER
from .schema import CanonicalAttachment, SolvedAttachment


class AttachmentResolver(
  Resolver[SolvedAttachment, bytes],
  rso_type=ATTACHMENT_RESOLVER,
):
  def __post_init__(self, raw_content: bytes | None = None) -> None:
    self._canonical = CanonicalAttachment.from_block_content(self._block.content)

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SolvedAttachment:
    async with graph_uow(repeatable_read=True) as uow:
      entries = await read_attachments(uow, (self._block,))
    solved, _ = entries[self.block_id]
    self._canonical = solved.canonical
    return solved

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
