from contextlib import suppress
import datetime

from sqlalchemy.exc import NoResultFound

from app.business.info_base.resolver import ResolverManager
from app.business.info_base.storage import StorageManager, WritableStorage
from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.business.info_base.storage.external import ExternalWritableStorage
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .graph import (
  ATTACHMENT_FILE_ORIGIN,
  ATTACHMENT_RELATION_PREFIX,
  ATTACHMENT_RESOLVER,
  CONTENT_RELATION,
  MemoRead,
  attachment_owners,
  attachment_positions,
  find_root,
  is_attachment,
)
from .schema import CanonicalAttachment, SolvedAttachment


DATABASE_BINARY_STORAGE_ID = -4
logger = DiagnosticLogger()


class AttachmentNotFoundError(LookupError):
  pass


class AttachmentOwnershipError(ValueError):
  pass


class AttachmentStorageUnavailableError(LookupError):
  pass


def _single_owner(key: int, owners: list[RelationModel]) -> int | None:
  if len(owners) > 1:
    raise AttachmentOwnershipError(f"Attachment attachments/{key} has multiple memo owners")
  return owners[0].from_block_id if owners else None


async def _owner_id(key: int, uow: GraphUnitOfWork) -> int | None:
  return _single_owner(key, (await attachment_owners(uow, {key}))[key])


async def _attachment(
  key: int, uow: GraphUnitOfWork, *, lock: bool = False
) -> BlockModel | None:
  block = await uow.blocks.get(key, lock=lock)
  return block if block and is_attachment(block) else None


async def solve_attachment(
  block: BlockModel, page: MemoRead, *, refresh: bool = False
) -> SolvedAttachment:
  if block.id is None or not is_attachment(block):
    raise TypeError(f"Block {block.id} is not a Memos attachment")
  metadata = block.file_metadata
  if metadata is None:
    solved = await page.resolver(block).get_solved_content(refresh=refresh)
    if not isinstance(solved, SolvedAttachment):
      raise TypeError("Attachment resolver returned an unexpected solved value")
    return solved

  ResolverManager.get(block)
  return SolvedAttachment(
    block_id=block.id,
    content_block_id=block.id,
    canonical=CanonicalAttachment.model_validate(
      metadata.model_dump(include=set(CanonicalAttachment.model_fields))
    ),
    owner_memo_id=_single_owner(block.id, page.relations[block.id]),
  )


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
) -> dict[int, BlockModel]:
  """Lock all affected attachments together and return only exclusive removals."""
  requested = set(ids)
  if len(requested) != len(ids):
    raise AttachmentOwnershipError("Attachment list contains duplicate identities")
  affected = requested | {edge.to_block_id for edge in current}
  blocks = await uow.blocks.get_many_indexed(affected, lock=True)
  valid = {key for key, block in blocks.items() if is_attachment(block)}
  owners = await attachment_owners(uow, valid)
  for key in sorted(requested):
    if key not in valid:
      raise AttachmentNotFoundError(f"Attachment attachments/{key} not found")
    owner = _single_owner(key, owners[key])
    if owner is not None and owner != memo_id:
      raise AttachmentOwnershipError(f"Attachment attachments/{key} already has an owner")
  return {
    key: blocks[key]
    for key in valid - requested
    if all(edge.from_block_id == memo_id for edge in owners[key])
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
    edge.to_block_id = key
  for edge in current[len(ids) :]:
    await uow.relations.remove(edge)
  await uow.relations.create_many(
    RelationCreateForm(
      from_block_id=memo_id, to_block_id=key, content=f"{ATTACHMENT_RELATION_PREFIX}{i}"
    )
    for i, key in enumerate(ids[len(current) :], start=len(current))
  )
  deferred = []
  for key in sorted(removed):
    if not await _delete_component(removed[key], uow, defer_external=True):
      deferred.append(key)
  return tuple(deferred)


async def _delete_component(
  block: BlockModel,
  uow: GraphUnitOfWork,
  *,
  defer_external: bool = False,
  explicit: bool = False,
) -> bool:
  """Clean up a verified, locked attachment. False defers an external delete."""
  attachment_id = block.id
  if attachment_id is None:
    raise ValueError("Attachment block has no identity")
  if await uow.relations.get(attachment_id, include_out=False):
    if explicit:
      raise AttachmentOwnershipError(
        f"Attachment attachments/{attachment_id} is referenced"
      )
    return True

  content_block = block
  content_id = attachment_id
  if block.file_metadata is None:
    targets = await uow.relations.get_outgoing_blocks(
      (attachment_id,), CONTENT_RELATION, lock=True
    )
    if len(targets) != 1:
      raise AttachmentOwnershipError(
        f"Attachment attachments/{attachment_id} must have exactly one content relation"
      )
    link, content_block = targets[0]
    content_id = link.to_block_id
    references = await uow.relations.get(content_id, include_out=False)
    if content_block.file_metadata is not None or any(
      edge.id != link.id for edge in references
    ):
      await uow.blocks.delete(attachment_id)
      return True

  ResolverManager.get(content_block)
  if content_block.storage is None:
    raise TypeError("Attachment semantic content must use writable storage")
  record = await uow.storage.get(content_block.storage)
  storage = StorageManager.from_record(record)
  if not isinstance(storage, WritableStorage):
    raise TypeError("Attachment semantic content storage is not writable")
  external = isinstance(storage, ExternalWritableStorage)
  if external and defer_external:
    return False
  await uow.blocks.delete(attachment_id)
  removed = await storage.delete_content(content_block.storage_pointer, uow.storage)
  if not removed and external:
    raise OSError("Attachment storage declined to delete the object")
  if content_id != attachment_id:
    await uow.blocks.delete(content_id)
  return True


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
      semantic = ResolverManager.match_media_type(canonical.media_type) or "core.file.v1"
      pointer = await write_pointer(uow.storage)
      metadata = FileMetadata(**canonical.model_dump(), origin=ATTACHMENT_FILE_ORIGIN)
      block = await uow.blocks.create(
        BlockForm(
          resolver=semantic,
          storage=storage.storage_id,
          content=metadata.wrap(pointer),
        )
      )
      if block.id is None:
        raise RuntimeError("Persisted attachment has no block ID")
      if memo_id is not None:
        current = await memo_attachments(memo_id, uow)
        await _check_claims(memo_id, tuple(edge.to_block_id for edge in current), uow)
        await uow.relations.create(
          memo_id, block.id, f"{ATTACHMENT_RELATION_PREFIX}{len(current)}"
        )

    return SolvedAttachment(
      block_id=block.id,
      content_block_id=block.id,
      canonical=canonical,
      owner_memo_id=memo_id,
    )

  @classmethod
  async def list(cls) -> tuple[SolvedAttachment, ...]:
    async with graph_uow(repeatable_read=True) as uow:
      direct = await uow.blocks.get_by_file_origin(ATTACHMENT_FILE_ORIGIN)
      legacy = await uow.blocks.get_by_resolvers((ATTACHMENT_RESOLVER,))
      blocks = sorted(
        (*direct, *(block for block in legacy if block.file_metadata is None)),
        key=lambda block: (block.created_at, block.id or 0),
        reverse=True,
      )
      page = MemoRead()
      await page.load_attachment_blocks(uow, blocks)
    return tuple([await solve_attachment(block, page) for block in blocks])

  @classmethod
  async def download(cls, attachment_id: int, filename: str) -> tuple[str, bytes]:
    async with graph_uow(repeatable_read=True) as uow:
      block = await _attachment(attachment_id, uow)
      if block is None:
        raise AttachmentNotFoundError(f"Attachment attachments/{attachment_id} not found")
      page = MemoRead()
      await page.load_attachment_blocks(uow, (block,))
    solved = await solve_attachment(block, page)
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
      owners = (await attachment_owners(uow, {attachment_id}))[attachment_id]
      owner = owners[0].from_block_id if len(owners) == 1 else None
      memo = await find_root(owner, uow, lock=True) if owner is not None else None
      block = await _attachment(attachment_id, uow, lock=True)
      if block is None:
        raise AttachmentNotFoundError(f"Attachment attachments/{attachment_id} not found")
      if await _owner_id(attachment_id, uow) != owner:
        raise AttachmentOwnershipError("Attachment owner changed during deletion")
      if owner is not None:
        if memo is None:
          raise AttachmentOwnershipError("Attachment owner is not a memo")
        current = await memo_attachments(owner, uow)
        position = 0
        for edge in current:
          if edge.to_block_id == attachment_id:
            await uow.relations.remove(edge)
          else:
            edge.content = f"{ATTACHMENT_RELATION_PREFIX}{position}"
            position += 1
      await _delete_component(block, uow, explicit=True)

  @classmethod
  async def cleanup_detached(cls, attachment_ids: tuple[int, ...], memo_id: int) -> None:
    for attachment_id in attachment_ids:
      try:
        async with graph_uow() as uow:
          block = await _attachment(attachment_id, uow, lock=True)
          if block is not None:
            await _delete_component(block, uow)
      except Exception:
        with suppress(Exception):
          logger.exception(
            "Best-effort memo attachment cleanup failed",
            extra={"memo_id": memo_id, "attachment_id": attachment_id},
          )
