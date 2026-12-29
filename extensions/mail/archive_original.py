"""Storage-backed originals for explicitly imported archive Email Blocks."""

from contextlib import AsyncExitStack
from dataclasses import dataclass
from hashlib import sha256

import pydantic

from app.business.info_base.storage import StorageManager, WritableStorage
from app.business.source.config import resolve_writable_storage_async
from app.persistence.source.uow import SourceUnitOfWork
from app.schemas.info_base import row_id
from app.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from app.schemas.info_base.relation import RelationModel
from app.schemas.source import SourceModel
from inkcre_core.business.info_base.files import FILE_RESOLVER
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow

from .archive import ParsedArchiveMessage
from .reconcile import EMAIL_RESOLVER, MAILBOX_RESOLVER, _json
from .schema import ArchiveContainsRelation


ORIGINAL_ORIGIN_PREFIX = "extensions.mail.archive.eml.sha256:"


class ArchiveOriginalError(ValueError):
  """A controlled diagnostic about archive provenance or original bytes."""


def _origin(digest: str) -> str:
  return ORIGINAL_ORIGIN_PREFIX + digest


async def _original_links(graph: GraphUnitOfWork, email_id: int) -> list[BlockModel]:
  return [
    block
    for _, block in await graph.relations.get_outgoing_blocks((email_id,), "content")
    if (metadata := block.file_metadata) is not None
    and metadata.origin is not None
    and metadata.origin.startswith(ORIGINAL_ORIGIN_PREFIX)
  ]


async def _verified_bytes(graph: GraphUnitOfWork, block: BlockModel, digest: str) -> bytes:
  metadata = block.file_metadata
  if (
    block.resolver != FILE_RESOLVER
    or block.storage is None
    or metadata is None
    or metadata.origin != _origin(digest)
    or metadata.media_type != "message/rfc822"
  ):
    raise ArchiveOriginalError("Original EML Block does not match archive provenance")
  storage = StorageManager.from_record(await graph.storage.get(block.storage))
  data = (
    await storage.read_content(block.storage_pointer, graph.storage)
    if isinstance(storage, WritableStorage)
    else await storage.get_raw_content(block.storage_pointer)
  )
  if (
    not isinstance(data, bytes)
    or metadata.size != len(data)
    or sha256(data).hexdigest() != digest
  ):
    raise ArchiveOriginalError("Original EML bytes do not match the archive digest")
  return data


async def ensure_archive_original(
  uow: SourceUnitOfWork,
  writes: AsyncExitStack,
  source: SourceModel,
  email: BlockModel,
  parsed: ParsedArchiveMessage,
) -> BlockModel:
  """Create or reuse an original in the enclosing message transaction."""
  digest = parsed.fact.archive_sha256
  if sha256(parsed.raw).hexdigest() != digest:
    raise ArchiveOriginalError("Supplied message bytes do not match the archive digest")
  email_id = row_id(email)
  links = await _original_links(uow.graph, email_id)
  if links:
    if len(links) != 1:
      raise ArchiveOriginalError("Archive Email links to multiple original EML Blocks")
    await _verified_bytes(uow.graph, links[0], digest)
    return links[0]

  # The caller owns the archive import transaction lock, including discovery
  # and creation by origin. The same bytes can be reused across archive Sources.
  originals = await uow.graph.blocks.get_by_file_origin(_origin(digest), lock=True)
  if originals:
    if len(originals) != 1:
      raise ArchiveOriginalError("Archive digest identifies multiple original EML Blocks")
    original = originals[0]
    await _verified_bytes(uow.graph, original, digest)
  else:
    storage = await resolve_writable_storage_async(source, uow)
    write = await writes.enter_async_context(storage.prepare_write(parsed.raw))
    pointer = await write(uow.graph.storage)
    metadata = FileMetadata(
      filename=f"{digest}.eml",
      media_type="message/rfc822",
      size=len(parsed.raw),
      origin=_origin(digest),
    )
    original = await uow.graph.blocks.create(
      BlockForm(
        resolver=FILE_RESOLVER,
        storage=storage.storage_id,
        content=metadata.wrap(pointer),
      )
    )
  await uow.graph.relations.fetchsert(
    RelationModel(from_block_id=email_id, to_block_id=row_id(original), content="content")
  )
  return original


@dataclass(frozen=True)
class ArchiveOriginal:
  digest: str
  raw: bytes
  original_id: int
  memberships: tuple[ArchiveContainsRelation, ...]


async def read_archive_original(email_id: int) -> ArchiveOriginal:
  """Read an original only when an explicitly selected Email has archive provenance."""
  async with graph_uow() as graph:
    email = await graph.blocks.get(email_id)
    if email is None or email.resolver != EMAIL_RESOLVER:
      raise ArchiveOriginalError("Expected an existing archive Email Block")

    memberships = []
    for edge in await graph.relations.get(email_id, include_out=False):
      value = _json(edge.content)
      if not value or value.get("type") != "contains" or "archive_sha256" not in value:
        continue
      box = await graph.blocks.get(edge.from_block_id)
      if box is None or box.resolver != MAILBOX_RESOLVER:
        raise ArchiveOriginalError("Archive membership has no valid Mailbox")
      try:
        memberships.append(ArchiveContainsRelation.model_validate(value))
      except pydantic.ValidationError:
        raise ArchiveOriginalError("Archive membership is malformed") from None

    if not memberships:
      raise ArchiveOriginalError("Email has no offline archive membership")
    digests = {membership.archive_sha256 for membership in memberships}
    if len(digests) != 1:
      raise ArchiveOriginalError("Archive Email has conflicting original digests")
    digest = digests.pop()
    links = await _original_links(graph, email_id)
    if not links:
      raise ArchiveOriginalError(
        "Archive Email has no saved original EML; re-import its source file"
      )
    if len(links) != 1:
      raise ArchiveOriginalError("Archive Email links to multiple original EML Blocks")
    original = links[0]
    data = await _verified_bytes(graph, original, digest)
    return ArchiveOriginal(digest, data, row_id(original), tuple(memberships))
