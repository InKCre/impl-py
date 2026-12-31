from contextlib import AsyncExitStack
from hashlib import sha256
from mimetypes import guess_type
from pathlib import PurePosixPath

from pydantic import BaseModel

from app.business.source import SourceBase, SourceManager
from inkcre_core.business.info_base.files import FILE_RESOLVER
from inkcre_core.business.source.config import resolve_writable_storage_async
from inkcre_core.persistence.source.uow import SourceUnitOfWork, source_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceModel

from .protocol import RemoteFile, WebDAVClient
from .schema import (
  CONTAINS_RELATION,
  CONTENT_RELATION,
  REVISION_RESOLVER,
  FileRevision,
  WebDAVError,
  WebDAVSourceConfig,
  load_connection,
)


def _id(block: BlockModel) -> int:
  if block.id is None:
    raise RuntimeError("WebDAV Block has no persisted ID")
  return block.id


async def _source_anchor(
  uow: SourceUnitOfWork, source_id: int, config: WebDAVSourceConfig
) -> tuple[SourceModel, int]:
  source = await uow.sources.get(source_id, lock=True)
  if source is None or WebDAVSourceConfig.model_validate(source.config) != config:
    raise WebDAVError("WebDAV Source configuration changed during collection")
  anchor = await SourceManager.ensure_block_async(source, uow)
  return source, _id(anchor)


async def _revisions(
  uow: SourceUnitOfWork, anchor: int, file: RemoteFile
) -> list[tuple[BlockModel, FileRevision]]:
  links = await uow.graph.relations.get_outgoing_blocks(
    (anchor,),
    CONTAINS_RELATION,
    target_field=((REVISION_RESOLVER,), "url", (str(file.url),)),
  )
  return [(block, FileRevision.model_validate_json(block.content)) for _, block in links]


async def _content(uow: SourceUnitOfWork, revision: BlockModel) -> BlockModel | None:
  links = await uow.graph.relations.get_outgoing_blocks((_id(revision),), CONTENT_RELATION)
  if not links:
    return None
  if (
    len(links) != 1 or links[0][1].resolver != FILE_RESOLVER or links[0][1].storage is None
  ):
    raise WebDAVError("WebDAV revision has invalid file relations")
  return links[0][1]


async def _already_observed(
  source_id: int, config: WebDAVSourceConfig, file: RemoteFile
) -> bool:
  if file.etag is None:
    return False
  async with source_uow() as uow:
    _, anchor = await _source_anchor(uow, source_id, config)
    for block, revision in await _revisions(uow, anchor, file):
      if revision.etag == file.etag and await _content(uow, block) is not None:
        return True
  return False


async def _persist_revision(
  source_id: int, config: WebDAVSourceConfig, file: RemoteFile, raw: bytes, etag: str | None
) -> None:
  revision = FileRevision(
    url=str(file.url),
    path=file.path,
    sha256=sha256(raw).hexdigest(),
    etag=etag,
    last_modified=file.last_modified,
  )
  # A short per-file graph transaction makes retries and concurrent jobs reuse
  # an existing immutable byte snapshot, even when an ETag was unavailable.
  async with AsyncExitStack() as writes, source_uow() as uow:
    source, anchor = await _source_anchor(uow, source_id, config)
    matches = [
      (block, previous)
      for block, previous in await _revisions(uow, anchor, file)
      if previous.sha256 == revision.sha256
    ]
    if len(matches) > 1:
      raise WebDAVError("WebDAV file revision has duplicate roots")
    if matches:
      root, previous = matches[0]
      # Server metadata may change while file bytes stay identical.
      if previous != revision:
        root.content = revision.model_dump_json()
        await uow.graph.blocks.save(root)
      if await _content(uow, root) is not None:
        return
    else:
      root = await uow.graph.blocks.create(
        BlockForm(resolver=REVISION_RESOLVER, content=revision.model_dump_json())
      )
      await uow.graph.relations.create(anchor, _id(root), CONTAINS_RELATION)

    storage = await resolve_writable_storage_async(source, uow)
    write = await writes.enter_async_context(storage.prepare_write(raw))
    pointer = await write(uow.graph.storage)
    filename = PurePosixPath(file.path).name
    metadata = FileMetadata(
      filename=filename,
      media_type=guess_type(filename)[0] or "application/octet-stream",
      size=len(raw),
      origin=f"{revision.url}#sha256={revision.sha256}",
    )
    content = await uow.graph.blocks.create(
      BlockForm(
        resolver=FILE_RESOLVER, storage=storage.storage_id, content=metadata.wrap(pointer)
      )
    )
    await uow.graph.relations.create(_id(root), _id(content), CONTENT_RELATION)


class Source(SourceBase[WebDAVSourceConfig], config_cls=WebDAVSourceConfig):
  """Read existing files recursively from one authorized WebDAV collection."""

  async def collect(self, job: JobModel, config: BaseModel) -> None:
    del job, config
    configured = await self.get_config()
    connection = load_connection(configured)
    async with source_uow() as uow:
      await _source_anchor(uow, self._id, configured)
    failures = 0
    first_error = ""
    async with WebDAVClient(configured, connection) as client:
      async for file in client.files():
        if await _already_observed(self._id, configured, file):
          continue
        try:
          raw, etag = await client.get(file)
        except WebDAVError as error:
          failures += 1
          if failures == 1:
            first_error = str(error)
          continue
        await _persist_revision(self._id, configured, file, raw, etag)
    if failures:
      raise WebDAVError(
        f"{failures} WebDAV files could not be read; first error: {first_error}"
      )
