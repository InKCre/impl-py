from collections import defaultdict
from collections.abc import Iterable
from contextlib import suppress
import datetime

from sqlalchemy.exc import NoResultFound

from app.business.info_base.resolver import ResolverManager
from app.business.info_base.storage import StorageManager, WritableStorage
from app.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from app.schemas.info_base import row_id
from app.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from app.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.business.info_base.storage.external import ExternalWritableStorage
from inkcre_core.libs.obsrv.main import DiagnosticLogger

from .graph import (
  ATTACHMENT_FILE_ORIGIN,
  ATTACHMENT_RELATION_PREFIX,
  ATTACHMENT_RESOLVER,
  CONTENT_RELATION,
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


async def read_attachments(
  uow: GraphUnitOfWork, blocks: Iterable[BlockModel]
) -> dict[int, tuple[SolvedAttachment, BlockModel]]:
  """Read the Memos directory and original pointers, without fetching file bytes."""
  files = {row_id(block): block for block in blocks}
  owners = await attachment_owners(uow, set(files))
  legacy = [key for key, block in files.items() if block.file_metadata is None]
  targets: defaultdict[int, list[BlockModel]] = defaultdict(list)
  for edge, target in await uow.relations.get_outgoing_blocks(legacy, CONTENT_RELATION):
    targets[edge.from_block_id].append(target)

  entries = {}
  for key, block in files.items():
    if not is_attachment(block):
      raise TypeError(f"Block {key} is not a Memos attachment")
    metadata = block.file_metadata
    if metadata is None:
      if len(targets[key]) != 1:
        raise ValueError(
          f"Attachment attachments/{key} must have exactly one content relation"
        )
      content = targets[key][0]
      if (
        meta := content.file_metadata
      ) is not None and meta.origin != ATTACHMENT_FILE_ORIGIN:
        raise ValueError(f"Attachment content block {content.id} belongs to another source")
      ResolverManager.get(content)
      canonical = CanonicalAttachment.from_block_content(block.content)
    else:
      content = block
      canonical = CanonicalAttachment.model_validate(
        metadata.model_dump(include=set(CanonicalAttachment.model_fields))
      )
    entries[key] = (
      SolvedAttachment(
        block_id=key,
        content_block_id=row_id(content),
        canonical=canonical,
        owner_memo_id=_single_owner(key, owners[key]),
      ),
      content,
    )
  return entries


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
) -> None:
  """Serialize competing claims by locking the requested files in ID order."""
  requested = set(ids)
  if len(requested) != len(ids):
    raise AttachmentOwnershipError("Attachment list contains duplicate identities")
  blocks = await uow.blocks.get_many_indexed(requested, lock=True)
  valid = {key for key, block in blocks.items() if is_attachment(block)}
  owners = await attachment_owners(uow, valid)
  for key in sorted(requested):
    if key not in valid:
      raise AttachmentNotFoundError(f"Attachment attachments/{key} not found")
    owner = _single_owner(key, owners[key])
    if owner is not None and owner != memo_id:
      raise AttachmentOwnershipError(f"Attachment attachments/{key} already has an owner")


async def set_memo_attachments(
  memo_id: int,
  ids: tuple[int, ...],
  uow: GraphUnitOfWork,
  *,
  current: tuple[RelationModel, ...],
) -> tuple[int, ...]:
  """The caller owns the new or locked memo. Preserve the identity of each shared slot."""
  await _check_claims(memo_id, ids, uow)
  removed = {edge.to_block_id for edge in current}.difference(ids)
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
  return tuple(sorted(removed))


async def _delete_component(
  block: BlockModel, uow: GraphUnitOfWork, *, explicit: bool = False
) -> None:
  """After locking the file, respect any reference acquired since detachment."""
  attachment_id = row_id(block)
  if await uow.relations.get(attachment_id, include_out=False):
    if explicit:
      raise AttachmentOwnershipError(
        f"Attachment attachments/{attachment_id} is referenced"
      )
    return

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
      return

    ResolverManager.get(content_block)
  if content_block.storage is None:
    raise TypeError("Attachment semantic content must use writable storage")
  record = await uow.storage.get(content_block.storage)
  storage = StorageManager.from_record(record)
  if not isinstance(storage, WritableStorage):
    raise TypeError("Attachment semantic content storage is not writable")
  await uow.blocks.delete(attachment_id)
  removed = await storage.delete_content(content_block.storage_pointer, uow.storage)
  if not removed and isinstance(storage, ExternalWritableStorage):
    raise OSError("Attachment storage declined to delete the object")
  if content_id != attachment_id:
    await uow.blocks.delete(content_id)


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
      entries = await read_attachments(uow, blocks)
    return tuple(item for item, _ in entries.values())

  @classmethod
  async def download(cls, attachment_id: int, filename: str) -> tuple[str, bytes]:
    async with graph_uow(repeatable_read=True) as uow:
      block = await _attachment(attachment_id, uow)
      if block is None:
        raise AttachmentNotFoundError(f"Attachment attachments/{attachment_id} not found")
      solved, content_block = (await read_attachments(uow, (block,)))[attachment_id]
    if solved.canonical.filename != filename:
      raise AttachmentNotFoundError(
        f"Attachment filename does not match attachments/{attachment_id}"
      )
    try:
      if solved.block_id == solved.content_block_id:
        content = await content_block.get_hydrated_content()
      else:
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
