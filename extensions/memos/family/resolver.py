from app.business.info_base.resolver import Resolver, TextProjectionContext
from app.business.info_base.resolver.label import format_label
from app.persistence.info_base.uow import graph_uow
from app.schemas.info_base.block import BlockForm

from .graph import MEMO_RESOLVER
from .schema import CanonicalMemo, SolvedMemo
from .service import read_memos


class MemoResolver(Resolver[SolvedMemo, str], rso_type=MEMO_RESOLVER):
  """Resolve CanonicalMemo v1 content together with graph-owned links."""

  def __post_init__(self, raw_content: str | None = None) -> None:
    if raw_content is None:
      raise ValueError("CanonicalMemo v1 requires inline JSON content")
    self._canonical = CanonicalMemo.from_block_content(raw_content)

  @classmethod
  def create_block(cls, content: CanonicalMemo, storage=None) -> BlockForm:
    if storage is not None:
      raise ValueError("CanonicalMemo v1 root content must be inline")
    return BlockForm(
      resolver=cls.__rsotype__,
      content=content.to_block_content(),
    )

  async def _get_solved_content(
    self,
    *,
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> SolvedMemo:
    async with graph_uow(repeatable_read=True) as uow:
      (solved,) = await read_memos(uow, (self._block,))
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
      self._canonical = CanonicalMemo.from_block_content(
        await self.get_raw_content(refresh=True)
      )
    return self._canonical.body

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label("memo", await self.get_text(refresh=refresh), first_line=True)


__all__ = ["MemoResolver"]
