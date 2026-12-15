import datetime

from sqlalchemy.exc import NoResultFound

from app.business.info_base.resolver import ResolverManager
from app.business.info_base.storage import StorageManager, WritableStorage
from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.schemas.info_base.block import BlockForm, BlockModel
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.business.info_base.storage.external import ExternalWritableStorage
from libs.obsrv.main import get_logger

from .graph import (
  ATTACHMENT_RELATION_PREFIX,
  ATTACHMENT_RESOLVER,
  CONTENT_RELATION,
  MemoRead,
  attachment_blocks,
  attachment_owners,
  attachment_positions,
  find_root,
)
from .schema import CanonicalAttachment, SolvedAttachment


DATABASE_BINARY_STORAGE_ID = -4
logger = get_logger()


class AttachmentNotFoundError(LookupError):
  pass


class AttachmentOwnershipError(ValueError):
  pass


class AttachmentStorageUnavailableError(LookupError):
  pass


def _single_owner(key: int, owners: list[RelationModel]) -> int | None:
  if len(owners) > 1:
    raise AttachmentOwnershipError(f"Attachment attachments/{key} has multiple memo owners")
  return owners[0].from_ if owners else None


async def _owner_id(key: int, uow: GraphUnitOfWork) -> int | None:
  return _single_owner(key, (await attachment_owners(uow, {key}))[key])


async def _create_attachment(
  canonical: CanonicalAttachment,
  uow: GraphUnitOfWork,
  *,
  storage_id: int,
  pointer: str,
) -> BlockModel:
  semantic = ResolverManager.match_media_type(canonical.media_type) or "core.file.v1"
  metadata_block, content_block = await uow.blocks.create_many(
    (
      BlockForm(resolver=ATTACHMENT_RESOLVER, content=canonical.to_block_content()),
      BlockForm(resolver=semantic, storage=storage_id, content=pointer),
    )
  )
  if metadata_block.id is None or content_block.id is None:
    raise RuntimeError("Persisted attachment graph contains an unassigned block ID")
  await uow.relations.create(metadata_block.id, content_block.id, CONTENT_RELATION)
  return metadata_block


async def _attachment(
  key: int, uow: GraphUnitOfWork, *, lock: bool = False
) -> BlockModel | None:
  block = await uow.blocks.get(key, lock=lock)
  return block if block and block.resolver == ATTACHMENT_RESOLVER else None


async def memo_attachments(memo_id: int, uow: GraphUnitOfWork) -> tuple[RelationModel, ...]:
  return attachment_positions(
    await uow.relations.get_outgoing_many(
      (memo_id,), content_prefix=ATTACHMENT_RELATION_PREFIX
    )
  )


async def _check_claims(
  memo_id: int,
  ids: tuple[int, ...],
  uow: GraphUnitOfWork,
  current: tuple[RelationModel, ...] = (),
) -> set[int]:
  """Lock all affected attachments together and return only exclusive removals."""
  requested = set(ids)
  if len(requested) != len(ids):
    raise AttachmentOwnershipError("Attachment list contains duplicate identities")
  affected = requested | {edge.to_ for edge in current}
  blocks = await attachment_blocks(uow, affected, lock=True)
  owners = await attachment_owners(uow, affected)
  for key in sorted(requested):
    if key not in blocks or blocks[key].resolver != ATTACHMENT_RESOLVER:
      raise AttachmentNotFoundError(f"Attachment attachments/{key} not found")
    owner = _single_owner(key, owners[key])
    if owner is not None and owner != memo_id:
      raise AttachmentOwnershipError(f"Attachment attachments/{key} already has an owner")
  return {
    key
    for key in affected - requested
    if key in blocks
    and blocks[key].resolver == ATTACHMENT_RESOLVER
    and all(edge.from_ == memo_id for edge in owners[key])
  }


async def set_memo_attachments(
  memo_id: int,
  ids: tuple[int, ...],
  uow: GraphUnitOfWork,
  *,
  current: tuple[RelationModel, ...],
) -> tuple[int, ...]:
  """The caller owns the new or locked memo. Preserve the identity of each shared slot."""
  removed = await _check_claims(memo_id, ids, uow, current)
  for edge, key in zip(current, ids, strict=False):
    edge.to_ = key
  for edge in current[len(ids) :]:
    await uow.relations.remove(edge)
  await uow.relations.create_many(
    RelationCreateForm(from_=memo_id, to_=key, content=f"{ATTACHMENT_RELATION_PREFIX}{i}")
    for i, key in enumerate(ids[len(current) :], start=len(current))
  )
  return tuple(
    [
      key
      for key in sorted(removed)
      if not await _delete_component(key, uow, defer_external=True)
    ]
  )


async def _delete_component(
  attachment_id: int, uow: GraphUnitOfWork, *, defer_external: bool = False
) -> bool:
  """Delete a locked attachment after verifying its ownership."""
  targets = await uow.relations.get_outgoing_blocks(
    (attachment_id,), CONTENT_RELATION, lock=True
  )
  if len(targets) != 1:
    raise AttachmentOwnershipError(
      f"Attachment attachments/{attachment_id} must have exactly one content relation"
    )
  link, content_block = targets[0]
  ResolverManager.get(content_block)
  owners = await uow.relations.get(link.to_, include_out=False, content=CONTENT_RELATION)
  if any(edge.from_ != attachment_id for edge in owners):
    return await uow.blocks.delete(attachment_id)

  if content_block.storage is None:
    raise TypeError("Attachment semantic content must use writable storage")
  record = await uow.storage.get(content_block.storage)
  storage = StorageManager.from_record(record)
  if not isinstance(storage, WritableStorage):
    raise TypeError("Attachment semantic content storage is not writable")
  external = isinstance(storage, ExternalWritableStorage)
  if external and defer_external:
    return False
  deleted = await uow.blocks.delete(attachment_id)
  removed = await storage.delete_content(content_block.content, uow.storage)
  if not removed and external:
    raise OSError("Attachment storage declined to delete the object")
  await uow.blocks.delete(link.to_)
  return deleted


class AttachmentApplicationService:
  @classmethod
  async def create(
    cls,
    *,
    filename: str,
    media_type: str,
    content: bytes,
    memo_id: int | None = None,
    storage_id: int | None = None,
  ) -> SolvedAttachment:
    canonical = CanonicalAttachment(
      filename=filename,
      media_type=media_type,
      size=len(content),
      created_at=datetime.datetime.now(datetime.UTC),
    )
    target_id = DATABASE_BINARY_STORAGE_ID if storage_id is None else storage_id
    try:
      async with graph_uow() as uow:
        storage = await StorageManager.resolve_write_target(target_id, uow.storage)
    except (LookupError, NoResultFound, ValueError) as error:
      raise AttachmentStorageUnavailableError() from error
    async with storage.prepare_write(content) as write_pointer, graph_uow() as uow:
      if memo_id is not None and await find_root(memo_id, uow, lock=True) is None:
        raise AttachmentNotFoundError(f"Memo memos/{memo_id} not found")
      block = await _create_attachment(
        canonical,
        uow,
        storage_id=storage.storage_id,
        pointer=await write_pointer(uow.storage),
      )
      if block.id is None:
        raise RuntimeError("Persisted attachment block has no ID")
      if memo_id is not None:
        current = await memo_attachments(memo_id, uow)
        await _check_claims(memo_id, tuple(edge.to_ for edge in current), uow)
        await uow.relations.create(
          memo_id, block.id, f"{ATTACHMENT_RELATION_PREFIX}{len(current)}"
        )

    return await cls._solve(block)

  @classmethod
  async def list(cls) -> tuple[SolvedAttachment, ...]:
    async with graph_uow(repeatable_read=True) as uow:
      blocks = sorted(
        await uow.blocks.get_by_resolvers((ATTACHMENT_RESOLVER,)),
        key=lambda block: (block.created_at, block.id or 0),
        reverse=True,
      )
      page = MemoRead()
      await page.load_edges(uow, {b.id for b in blocks if b.id is not None})
    return tuple([await cls._solve(block, page) for block in blocks])

  @classmethod
  async def download(cls, attachment_id: int, filename: str) -> tuple[str, bytes]:
    async with graph_uow(repeatable_read=True) as uow:
      block = await _attachment(attachment_id, uow)
      if block is None:
        raise AttachmentNotFoundError(f"Attachment attachments/{attachment_id} not found")
      page = MemoRead()
      await page.load_edges(uow, {attachment_id})
    solved = await cls._solve(block, page)
    if solved.canonical.filename != filename:
      raise AttachmentNotFoundError(
        f"Attachment filename does not match attachments/{attachment_id}"
      )
    content_block = page.blocks[solved.content_block_id]
    try:
      content = await ResolverManager.get(content_block).get_raw_content()
    except LookupError as error:
      raise AttachmentNotFoundError(
        f"Attachment attachments/{attachment_id} not found"
      ) from error
    if not isinstance(content, bytes):
      raise TypeError("Attachment storage returned non-binary content")
    return solved.canonical.media_type, content

  @classmethod
  async def delete(cls, attachment_id: int) -> None:
    async with graph_uow() as uow:
      # Lock the memo first, as in replacement. Recheck ownership after waiting.
      owner = await _owner_id(attachment_id, uow)
      if owner is not None:
        await uow.blocks.get(owner, lock=True)
      if await _attachment(attachment_id, uow, lock=True) is None:
        raise AttachmentNotFoundError(f"Attachment attachments/{attachment_id} not found")
      if await _owner_id(attachment_id, uow) != owner:
        raise AttachmentOwnershipError("Attachment owner changed during deletion")
      if owner is not None:
        current = await memo_attachments(owner, uow)
        for i, edge in enumerate(edge for edge in current if edge.to_ != attachment_id):
          edge.content = f"{ATTACHMENT_RELATION_PREFIX}{i}"
      await _delete_component(attachment_id, uow)

  @classmethod
  async def cleanup_detached(cls, attachment_ids: tuple[int, ...], memo_id: int) -> None:
    for attachment_id in attachment_ids:
      try:
        async with graph_uow() as uow:
          if (
            await _attachment(attachment_id, uow, lock=True)
            and await _owner_id(attachment_id, uow) is None
          ):
            await _delete_component(attachment_id, uow)
      except Exception:
        logger.exception(
          "Best-effort memo attachment cleanup failed",
          extra={"memo_id": memo_id, "attachment_id": attachment_id},
        )

  @classmethod
  async def _solve(
    cls, block: BlockModel, page: MemoRead | None = None
  ) -> SolvedAttachment:
    resolver = page.resolver(block) if page else ResolverManager.get(block)
    solved = await resolver.get_solved_content()
    if not isinstance(solved, SolvedAttachment):
      raise TypeError("Attachment resolver returned an unexpected solved value")
    return solved
