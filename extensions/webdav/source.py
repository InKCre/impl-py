"""Reconcile one successful collection listing with the Source's reference tree."""

from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from mimetypes import guess_type
from pathlib import PurePosixPath
from uuid import uuid4

from pydantic import BaseModel

from app.business.source import SourceBase, SourceManager
from inkcre_core.business.info_base.files import FILE_RESOLVER
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.resolver.folder import (
  CONTAINS_RELATION,
  FOLDER_RESOLVER,
  FolderContent,
)
from inkcre_core.business.info_base.storage.dav import WebDAVError, WebDAVPointer
from inkcre_core.persistence.source.uow import SourceUnitOfWork, source_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.schemas.info_base.storage import StorageModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceModel

from .protocol import Resource, WebDAVClient
from .schema import WebDAVSourceConfig


def _id(record: BlockModel | RelationModel | StorageModel) -> int:
  if record.id is None:
    raise RuntimeError("Missing persisted WebDAV record ID")
  return record.id


async def _storage(
  uow: SourceUnitOfWork, source: SourceModel, config: WebDAVSourceConfig
) -> int:
  """Bind to a concrete byte owner. No default write pool or copied credentials."""
  settings = {
    "connection_id": config.connection_id,
    "endpoint": config.collection_url,
    "timeout": config.request_timeout_seconds,
    "max_bytes": config.max_file_bytes,
  }
  repo = uow.graph.storage
  if source.storage is not None:
    current = await repo.get(source.storage)
    if current.type == "webdav" and current.config == settings:
      return source.storage
    if source.storage != source.state.get("storage"):
      raise WebDAVError("Clear the old snapshot target to bind WebDAV automatically.")
  await uow.graph.blocks.acquire_transaction_lock(
    f"webdav:{config.connection_id}:{config.collection_url}"
  )
  storage = await repo.find_configured("webdav", settings)
  if storage is None:
    storage = await repo.create(
      StorageModel(
        type="webdav", nickname=f"WebDAV · {config.connection_id}", config=settings
      )
    )
  source.storage = _id(storage)
  return source.storage


def _modified(value: str | None) -> datetime | None:
  if value is None:
    return None
  try:
    parsed = parsedate_to_datetime(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
  except (ValueError, TypeError, OverflowError):
    return None


def _form(entry: Resource, storage: int, origin: str) -> BlockForm:
  name = PurePosixPath(entry.path).name
  if entry.directory:
    folder = FolderContent(name=name, path=entry.path, origin=origin)
    return BlockForm(resolver=FOLDER_RESOLVER, content=folder.model_dump_json())
  media_type = entry.media_type
  if not media_type or media_type == "application/octet-stream":
    media_type = guess_type(name)[0] or "application/octet-stream"
  pointer = WebDAVPointer(
    path=entry.path,
    etag=entry.etag,
    modified_at=_modified(entry.last_modified),
    expected_size=entry.size,
  )
  metadata = FileMetadata(
    filename=name,
    origin=origin,
    media_type=media_type,
    size=entry.size,
  )
  return BlockForm(
    storage=storage,
    resolver=ResolverManager.match_media_type(media_type) or FILE_RESOLVER,
    content=metadata.wrap(pointer.model_dump_json(exclude_none=True)),
  )


def _origin(block: BlockModel) -> str | None:
  if block.resolver == FOLDER_RESOLVER:
    return FolderContent.model_validate_json(block.content).origin
  metadata = block.file_metadata
  return metadata.origin if metadata else None


async def _existing(
  uow: SourceUnitOfWork, anchor: int, prefix: str
) -> dict[str, tuple[RelationModel, BlockModel]]:
  """Traverse only our membership edges. Leave revision archives and other links alone."""
  result = {}
  parents = [anchor]
  while parents:
    children = await uow.graph.relations.get_outgoing_blocks(
      parents, CONTAINS_RELATION, lock=True
    )
    parents = []
    for link, block in children:
      origin = _origin(block)
      if not origin or not origin.startswith(prefix):
        continue
      path = origin.removeprefix(prefix)
      if path in result:
        raise WebDAVError("Duplicate WebDAV reference in Source tree")
      result[path] = (link, block)
      if block.resolver == FOLDER_RESOLVER:
        parents.append(_id(block))
  return result


def _parent(path: str) -> str:
  parent, slash, _ = path.rstrip("/").rpartition("/")
  return parent + slash


async def _reconcile(
  uow: SourceUnitOfWork, source: SourceModel, storage: int, entries: dict[str, Resource]
) -> dict[str, int]:
  graph = uow.graph
  anchor = _id(await SourceManager.ensure_block_async(source, uow))
  prefix = f"webdav:{source.id}/"
  previous = await _existing(uow, anchor, prefix)
  detached: list[tuple[RelationModel, BlockModel]] = []
  last_storage = source.state.get("storage")
  if last_storage and storage != last_storage:
    before = (await graph.storage.get(last_storage)).config
    after = (await graph.storage.get(storage)).config
    if any(before[key] != after[key] for key in ("endpoint", "connection_id")):
      # Repointing a Source must not retarget links to unrelated namesakes.
      detached.extend(previous.values())
      previous.clear()
  # An explicit MOVE carries identity, including the descendants of moved folders.
  # Do not guess identity from filenames, identical bytes, or an ETag alone.
  for old, new in source.state.get("moves", []):
    for path in list(previous):
      if path == old or (old.endswith("/") and path.startswith(old)):
        dest = new + path[len(old) :]
        if dest in previous:
          detached.append(previous.pop(dest))
        previous[dest] = previous.pop(path)
  ids = {"": anchor}
  creates = {}
  updates = []
  for path, entry in entries.items():
    form = _form(entry, storage, prefix + path)
    if path not in previous:
      creates[path] = form
      continue
    _, block = previous[path]
    ids[path] = _id(block)
    desired = (form.storage, form.resolver, form.content)
    if (block.storage, block.resolver, block.content) != desired:
      block.storage, block.resolver, block.content = desired
      updates.append(block)
    elif not entry.directory and not entry.etag and not _modified(entry.last_modified):
      # With no version evidence, give enabled indexers another chance on each scan.
      block.updated_at = datetime.now(UTC)
      updates.append(block)
  created = await graph.blocks.create_many(creates.values())
  ids.update((path, _id(block)) for path, block in zip(creates, created, strict=True))
  await graph.blocks.save_many(updates)
  add = []
  remove = []
  for path in entries:
    parent = ids[_parent(path)]
    if path in previous:
      link, _ = previous.pop(path)
      if link.from_ == parent:
        continue
      remove.append(_id(link))
    add.append(RelationCreateForm(from_=parent, to_=ids[path], content=CONTAINS_RELATION))
  detached.extend(previous.values())
  await graph.relations.delete_many(remove + [_id(link) for link, _ in detached])
  await graph.relations.create_many(add)
  await graph.blocks.delete_unlinked([_id(block) for _, block in detached])
  folders = sum(entry.directory for entry in entries.values())
  return {
    "files": len(entries) - folders,
    "folders": folders,
    "created": len(created),
    "updated": len(updates),
    "detached": len(detached),
  }


class Source(SourceBase[WebDAVSourceConfig], config_cls=WebDAVSourceConfig):
  """Discover WebDAV files and folders without copying originals."""

  async def collect(self, job: JobModel, config: BaseModel) -> None:
    record = await SourceManager.get(self._id)
    if record is None:
      raise WebDAVError("Missing WebDAV Source")
    configured = WebDAVSourceConfig.model_validate(record.config)
    # Every directory must be complete before absence means removal. No DB
    # transaction waits for DAV and no partial tree is published on failure.
    async with WebDAVClient(configured) as client:
      entries = {entry.path: entry async for page in client.walk() for entry in page}
    async with source_uow() as uow:
      source = await uow.sources.get(self._id, lock=True)
      if source is None or source.config != record.config:
        raise WebDAVError("WebDAV Source configuration changed during collection")
      if source.state != record.state:
        # Another complete scan committed, or a write queued a fresh scan.
        return
      if source.storage != record.storage:
        raise WebDAVError("WebDAV Storage changed during collection")
      storage = await _storage(uow, source, configured)
      counts = await _reconcile(uow, source, storage, entries)
      counts["over_read_limit"] = sum(
        entry.size is not None and entry.size > configured.max_file_bytes
        for entry in entries.values()
      )
      source.state = {
        "storage": storage,
        "scan": str(uuid4()),
        "completed_at": datetime.now(UTC).isoformat(),
        **counts,
      }
      await uow.sources.save(source)


async def schedule_refresh(
  source_id: int, config: WebDAVSourceConfig, move: tuple[str, str] | None
) -> int:
  """A successful remote change invalidates any in-flight listing."""
  from inkcre_core.business.job import JobManager
  from inkcre_core.business.source import SOURCE_COLLECT_JOB_TYPE
  from inkcre_core.schemas.job import JobStatus

  async with source_uow() as uow:
    source = await uow.sources.get(source_id, lock=True)
    if source is None or WebDAVSourceConfig.model_validate(source.config) != config:
      raise WebDAVError("Source configuration changed after the remote operation")
    admission = uow.graph.job_admission
    assert admission is not None
    pending = source.state.get("refresh_job")
    job = await admission.jobs.get(pending) if pending else None
    if not job or job.status != JobStatus.PENDING:
      job = await JobManager.create_in_uow(
        SOURCE_COLLECT_JOB_TYPE, {"source": source_id}, uow=admission
      )
    assert job.id
    moves = list(source.state.get("moves", []))
    if move:
      moves.append(list(move))
    source.state = {
      **source.state,
      "refresh_job": job.id,
      "change": str(uuid4()),
      "moves": moves,
    }
    await uow.sources.save(source)
    return job.id
