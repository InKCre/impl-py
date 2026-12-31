from collections import defaultdict

from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.schemas.info_base import row_id
from app.schemas.info_base.block import BlockModel
from app.schemas.info_base.relation import RelationModel

from . import graph
from .graph import MemoNotFoundError as MemoNotFoundError
from .attachment import (
  AttachmentApplicationService,
  memo_attachments,
  read_attachments,
  set_memo_attachments,
)
from .schema import (
  CanonicalMemo,
  CanonicalMemoPatch,
  CommentPage,
  MemoCursor,
  MemoPage,
  SolvedMemo,
)


async def read_memos(
  uow: GraphUnitOfWork, roots: tuple[BlockModel, ...]
) -> tuple[SolvedMemo, ...]:
  """The same projection for a page, a command result or an individual reader."""
  ids = tuple(row_id(block) for block in roots)
  outgoing: defaultdict[int, list[RelationModel]] = defaultdict(list)
  for edge in await uow.relations.get_outgoing_many(ids):
    outgoing[edge.from_block_id].append(edge)
  links = {key: graph.solve_memo_links(key, tuple(outgoing[key])) for key in ids}
  files = {file for link in links.values() for file in link.attachment_ids}
  attachments = await read_attachments(uow, await uow.blocks.get_many(files))
  if missing := files - attachments.keys():
    raise ValueError(f"Missing attachments: {sorted(missing)}")

  memos = []
  for block in roots:
    if block.storage is not None:
      raise ValueError("CanonicalMemo v1 requires inline JSON content")
    key = row_id(block)
    link = links[key]
    memos.append(
      SolvedMemo(
        block_id=key,
        canonical=CanonicalMemo.from_block_content(block.content),
        attachments=tuple(attachments[k][0] for k in link.attachment_ids),
        parent_id=link.parent_id,
        reference_ids=link.reference_ids,
      )
    )
  return tuple(memos)


def _inherit_visibility(memo: CanonicalMemo, parent: BlockModel) -> CanonicalMemo:
  visibility = CanonicalMemo.from_block_content(parent.content).visibility
  return memo.model_copy(update={"visibility": visibility})


class MemoApplicationService:
  """Coordinate memo commands while leaving protocol mapping to product adapters."""

  @classmethod
  async def create(
    cls,
    canonical: CanonicalMemo,
    *,
    attachment_ids: tuple[int, ...] = (),
    parent_id: int | None = None,
  ) -> SolvedMemo:
    async with graph_uow() as uow:
      if parent_id is not None:
        parent = await graph.require_root(parent_id, uow, lock=True)
        canonical = _inherit_visibility(canonical, parent)
      block = await graph.create_root(canonical, uow)
      key = row_id(block)
      if parent_id is not None:
        await uow.relations.create(key, parent_id, graph.PARENT_RELATION)
      await set_memo_attachments(key, attachment_ids, uow, current=())
      return (await read_memos(uow, (block,)))[0]

  @classmethod
  async def create_comment(
    cls,
    parent_id: int,
    canonical: CanonicalMemo,
    *,
    attachment_ids: tuple[int, ...] = (),
  ) -> SolvedMemo:
    return await cls.create(canonical, parent_id=parent_id, attachment_ids=attachment_ids)

  @classmethod
  async def update(
    cls,
    block_id: int,
    patch: CanonicalMemoPatch | None,
    *,
    attachment_ids: tuple[int, ...] | None = None,
  ) -> SolvedMemo:
    if patch is None and attachment_ids is None:
      raise ValueError("Memo update must select root fields or attachments")
    cleanup: tuple[int, ...] = ()
    async with graph_uow() as uow:
      block = await graph.require_root(block_id, uow, lock=True)
      if patch is not None:
        canonical = CanonicalMemo.from_block_content(block.content)
        updated = patch.apply(canonical)
        parents = await uow.relations.get(
          block_id, include_in=False, include_out=True, content=graph.PARENT_RELATION
        )
        if len(parents) > 1:
          raise ValueError(f"Memo memos/{block_id} has multiple parent relations")
        if parents:
          parent = await graph.find_root(parents[0].to_block_id, uow)
          if parent is None:
            raise ValueError(f"Memo memos/{block_id} has a missing parent")
          updated = _inherit_visibility(updated, parent)
        block.content = updated.to_block_content()
      if attachment_ids is not None:
        cleanup = await set_memo_attachments(
          block_id, attachment_ids, uow, current=await memo_attachments(block_id, uow)
        )

      (saved,) = await read_memos(uow, (block,))
    await AttachmentApplicationService.cleanup_detached(cleanup, block_id)
    return saved

  @classmethod
  async def list_top_level(
    cls,
    *,
    archived: bool,
    limit: int,
    after: MemoCursor | None = None,
  ) -> MemoPage:
    async with graph_uow(repeatable_read=True) as uow:
      selected, next_cursor = await graph.select_top_level_roots(
        uow, archived=archived, after=after, limit=limit
      )
      return MemoPage(memos=await read_memos(uow, selected), next_cursor=next_cursor)

  @classmethod
  async def list_comments(
    cls,
    parent_id: int,
    *,
    limit: int,
    after_block_id: int | None = None,
  ) -> CommentPage:
    async with graph_uow(repeatable_read=True) as uow:
      blocks, next_block_id, total_size = await graph.list_comment_roots(
        parent_id, uow, limit=limit, after_block_id=after_block_id
      )
      return CommentPage(
        comments=await read_memos(uow, blocks),
        next_block_id=next_block_id,
        total_size=total_size,
      )

  @classmethod
  async def delete(cls, block_id: int) -> None:
    # A reply concurrent with deletion must not become a new top-level memo.
    async with graph_uow(repeatable_read=True) as uow:
      detached = await graph.delete_tree(block_id, uow)
    await AttachmentApplicationService.cleanup_detached(detached, block_id)
