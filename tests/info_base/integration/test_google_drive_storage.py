"""Exercise Drive storage over HTTP with a local subset of the Drive v3 and OAuth APIs."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
from importlib.metadata import EntryPoint
from pathlib import Path
from secrets import token_urlsafe
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from aiohttp import BodyPartReader, web
from fastapi import FastAPI
import pytest
from yarl import URL

from app.business.extension.main import ExtensionHost
from app.business.extension.state import (
  ExtensionParticipation,
  ExtensionStore,
  InstalledExtension,
)
from extensions.google_drive import Extension, storage as google_drive
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.info_base.storage.http import StorageContentTooLargeError
from inkcre_core.business.source import SourceManager
from inkcre_core.schemas.info_base.storage import StorageModel


@dataclass
class _File:
  metadata: dict
  content: bytes


@dataclass
class _Upload:
  file_id: str
  metadata: dict
  expected_size: int
  creates_file: bool


class _DriveFixture:
  def __init__(self):
    self.config = {
      "folder_id": "fixture-folder",
      "client_id": "fixture-client",
      "client_secret": token_urlsafe(),
      "refresh_token": token_urlsafe(),
    }
    self.access_token = token_urlsafe()
    self.origin = URL()
    self.allocated: set[str] = set()
    self.files: dict[str, _File] = {}
    self.uploads: dict[str, _Upload] = {}
    self.fail_after_upload = False
    self.location_host = "127.0.0.1"

  async def refresh(self, request: web.Request) -> web.Response:
    assert "Authorization" not in request.headers
    assert await request.post() == {
      "client_id": self.config["client_id"],
      "client_secret": self.config["client_secret"],
      "refresh_token": self.config["refresh_token"],
      "grant_type": "refresh_token",
    }
    return web.json_response(
      {"access_token": self.access_token, "token_type": "Bearer", "expires_in": 3600}
    )

  def authorize(self, request: web.Request) -> None:
    assert request.headers.get("Authorization") == f"Bearer {self.access_token}"
    assert "Cookie" not in request.headers

  async def generate_ids(self, request: web.Request) -> web.Response:
    self.authorize(request)
    assert request.query["count"] == "1"
    file_id = f"drive_{len(self.allocated) + 1}"
    self.allocated.add(file_id)
    return web.json_response({"ids": [file_id], "space": "drive"})

  async def file(self, request: web.Request) -> web.Response:
    self.authorize(request)
    assert request.query["supportsAllDrives"] == "true"
    file_id = request.match_info["file_id"]
    current = self.files.get(file_id)
    if current is None:
      return web.Response(status=404)
    if request.method == "DELETE":
      del self.files[file_id]
      return web.Response(status=204)
    if request.query.get("alt") == "media":
      return web.Response(body=current.content, content_type="application/octet-stream")
    return web.json_response(
      {
        **current.metadata,
        "trashed": False,
        "sha256Checksum": hashlib.sha256(current.content).hexdigest(),
      }
    )

  async def start_upload(self, request: web.Request) -> web.Response:
    self.authorize(request)
    assert request.query["supportsAllDrives"] == "true"
    upload_type = request.query["uploadType"]
    if upload_type == "multipart":
      reader = await request.multipart()
      metadata_part = await reader.next()
      assert isinstance(metadata_part, BodyPartReader)
      metadata = await metadata_part.json()
      media_part = await reader.next()
      assert isinstance(media_part, BodyPartReader)
      assert media_part.headers["Content-Type"] == "application/octet-stream"
      content = await media_part.read()
      assert await reader.next() is None
    else:
      assert upload_type == "resumable"
      assert request.headers["X-Upload-Content-Type"] == "application/octet-stream"
      metadata = await request.json()
      content = None

    assert isinstance(metadata, dict)
    creates_file = request.method == "POST"
    file_id = metadata["id"] if creates_file else request.match_info["file_id"]
    if creates_file:
      assert file_id in self.allocated
      if file_id in self.files:
        return web.Response(status=409)
      assert metadata["parents"] == [self.config["folder_id"]]
      assert metadata["mimeType"] == "application/octet-stream"
    elif file_id not in self.files:
      return web.Response(status=404)

    if content is not None:
      return self.commit(file_id, metadata, content, creates_file)

    upload_id = token_urlsafe()
    self.uploads[upload_id] = _Upload(
      file_id, metadata, int(request.headers["X-Upload-Content-Length"]), creates_file
    )
    session_path = request.path if creates_file else request.path.rsplit("/", 1)[0]
    location = self.origin.with_host(self.location_host).with_path(session_path)
    location = location.with_query(uploadType="resumable", upload_id=upload_id)
    return web.Response(headers={"Location": str(location)})

  async def finish_upload(self, request: web.Request) -> web.Response:
    self.authorize(request)
    upload = self.uploads.pop(request.query["upload_id"])
    payload = await request.read()
    assert request.content_type == "application/octet-stream"
    assert request.content_length == len(payload) == upload.expected_size
    return self.commit(upload.file_id, upload.metadata, payload, upload.creates_file)

  def commit(
    self, file_id: str, metadata: dict, payload: bytes, creates_file: bool
  ) -> web.Response:
    if creates_file:
      self.files[file_id] = _File(metadata, payload)
    elif file_id in self.files:
      self.files[file_id].content = payload
    else:
      return web.Response(status=404)
    if self.fail_after_upload:
      self.fail_after_upload = False
      return web.Response(status=503)
    return web.json_response({"id": file_id})


@asynccontextmanager
async def _serve_drive(monkeypatch):
  drive = _DriveFixture()
  app = web.Application(client_max_size=8 * 1024 * 1024)
  files = "/drive/v3/files"
  upload = "/upload/drive/v3/files"
  app.router.add_post("/token", drive.refresh)
  app.router.add_get(f"{files}/generateIds", drive.generate_ids)
  app.router.add_get(f"{files}/{{file_id}}", drive.file)
  app.router.add_delete(f"{files}/{{file_id}}", drive.file)
  app.router.add_post(upload, drive.start_upload)
  app.router.add_patch(f"{upload}/{{file_id}}", drive.start_upload)
  app.router.add_put(upload, drive.finish_upload)
  app.router.add_put(f"{upload}/{{file_id}}", drive.finish_upload)
  runner = web.AppRunner(app)
  await runner.setup()
  try:
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    drive.origin = URL(f"http://127.0.0.1:{runner.addresses[0][1]}")
    monkeypatch.setattr(google_drive, "_TOKEN_URL", drive.origin.with_path("/token"))
    monkeypatch.setattr(google_drive, "_FILES_URL", drive.origin.with_path(files))
    monkeypatch.setattr(google_drive, "_UPLOAD_URL", drive.origin.with_path(upload))
    yield drive
  finally:
    await runner.cleanup()


def _storage_record(config: dict, storage_id: int = 41) -> StorageModel:
  return StorageModel(
    id=storage_id, type=google_drive.GoogleDriveStorage.__stgtype__, config=config
  )


def _storage(config: dict, storage_id: int = 41) -> google_drive.GoogleDriveStorage:
  return google_drive.GoogleDriveStorage(_storage_record(config, storage_id))


def test_drive_extension_publishes_storage_only_while_enabled(monkeypatch, async_runner):
  storage_class = google_drive.GoogleDriveStorage
  record = _storage_record(_DriveFixture().config)
  assert record.type == "extensions.google_drive.files"
  sync_types = AsyncMock()
  extension = InstalledExtension(name="inkcre/google-drive")
  selection = ExtensionParticipation(
    name=extension.name,
    peer_id=uuid4(),
    distribution="python",
    version="0.1.0",
    enabled=True,
  )
  entry_point = EntryPoint(
    "google_drive", "extensions.google_drive:Extension", "inkcre.core.extensions"
  )
  assert google_drive.__file__ is not None
  storage_path = Path(google_drive.__file__)
  distribution = Mock(files=(storage_path.with_name("__init__.py"), storage_path))
  distribution.locate_file.side_effect = Path
  acquired = Mock(entry_point=entry_point, distribution=distribution)
  association = Mock(entry_point=entry_point)
  host = ExtensionHost(store=Mock(spec=ExtensionStore))

  @asynccontextmanager
  async def graph_uow():
    yield SimpleNamespace(storage=SimpleNamespace(sync_types=sync_types))

  monkeypatch.setattr("inkcre_core.persistence.info_base.uow.graph_uow", graph_uow)
  monkeypatch.setattr(SourceManager, "sync_source_types_async", AsyncMock())

  async def run():
    with pytest.raises(LookupError):
      StorageManager.from_record(record)
    sync_types.assert_not_awaited()

    app = FastAPI()
    for _ in range(2):
      try:
        started = await host._start_acquired(
          app, extension, selection, association, acquired
        )
        assert started.extension_class is Extension
        assert isinstance(StorageManager.from_record(record), storage_class)
        sync_types.assert_awaited_once()
        (published,) = sync_types.await_args_list[0].args[0]
        assert published["id"] == record.type
        assert published["writable"] is True
        assert published["config_schema"] == storage_class.__configschema__
      finally:
        await host.close_running()

      with pytest.raises(LookupError):
        StorageManager.from_record(record)
      sync_types.assert_awaited_once()
      sync_types.reset_mock()

  async_runner.run(run())


def test_drive_round_trip_including_large_and_empty_objects(monkeypatch, async_runner):
  async def run():
    async with _serve_drive(monkeypatch) as drive:
      writer = _storage(drive.config)
      reader = _storage(drive.config)
      payload = b"\x00\xff" * (3 * 1024 * 1024)
      pointer = await writer.write_content(payload, None)
      next(iter(drive.files.values())).metadata["mimeType"] = "video/mp4"
      assert await reader.get_raw_content(pointer) == payload

      limited_reader = _storage({**drive.config, "max_bytes": len(payload) - 1})
      with pytest.raises(StorageContentTooLargeError):
        await limited_reader.get_raw_content(pointer)

      assert await writer.update_content(pointer, b"", None)
      assert await reader.get_raw_content(pointer) == b""
      assert await writer.update_content(pointer, b"\x00replacement\xff", None)
      assert await reader.get_raw_content(pointer) == b"\x00replacement\xff"
      assert await writer.delete_content(pointer, None)
      assert await writer.delete_content(pointer, None)
      assert not await writer.update_content(pointer, b"not recreated", None)
      with pytest.raises(LookupError):
        await reader.get_raw_content(pointer)
      assert not drive.files

      async with writer.prepare_write(b""):
        assert len(drive.files) == 1
      assert not drive.files

  async_runner.run(run())


def test_drive_recovers_committed_create_without_using_a_new_id(monkeypatch, async_runner):
  async def run():
    async with _serve_drive(monkeypatch) as drive:
      drive.fail_after_upload = True
      storage = _storage(drive.config)
      pointer = await storage.write_content(b"\x00saved\xff", None)
      assert await storage.get_raw_content(pointer) == b"\x00saved\xff"
      assert len(drive.allocated) == len(drive.files) == 1

  async_runner.run(run())


def test_drive_refuses_to_modify_files_outside_its_scope(monkeypatch, async_runner):
  async def run():
    async with _serve_drive(monkeypatch) as drive:
      storage = _storage(drive.config)
      pointer = await storage.write_content(b"preserve", None)
      wrong_storage = _storage(drive.config, storage_id=42)
      assert not await wrong_storage.delete_content(pointer, None)
      assert not await wrong_storage.update_content(pointer, b"foreign write", None)

      moved_file = next(iter(drive.files.values()))
      moved_file.metadata["parents"] = ["other-folder"]
      assert not await storage.delete_content(pointer, None)
      assert not await storage.update_content(pointer, b"foreign write", None)
      with pytest.raises(LookupError):
        await storage.get_raw_content(pointer)
      assert moved_file.content == b"preserve"

  async_runner.run(run())


def test_drive_rejects_upload_session_on_a_different_origin(monkeypatch, async_runner):
  async def run():
    async with _serve_drive(monkeypatch) as drive:
      drive.location_host = "localhost"
      with pytest.raises(OSError, match="unexpected upload session URL"):
        await _storage(drive.config).write_content(b"no upload", None)
      assert not drive.files

  async_runner.run(run())


@pytest.mark.database
def test_file_pool_reuse_and_aborted_extraction(monkeypatch, async_runner):
  from inkcre_core.business.info_base.files import (
    FILE_CONFIG_KEY,
    ZipMember,
    store_members,
    upload_file,
  )
  from inkcre_core.persistence.info_base.uow import graph_uow
  from tests.database import TestSession

  async def run():
    async with _serve_drive(monkeypatch) as drive:
      driver = google_drive.GoogleDriveStorage
      monkeypatch.setitem(StorageManager._STORAGE_CLASSES, driver.__stgtype__, driver)
      async with graph_uow() as graph:
        await graph.storage.sync_types([StorageManager._type_record(driver)])
        member = await graph.storage.create(
          StorageModel(type=driver.__stgtype__, config=drive.config)
        )
        pool = await graph.storage.create(
          StorageModel(type="writable_pool", config={"storage_ids": [member.id]})
        )
        await graph.configuration.replace(
          FILE_CONFIG_KEY, "core.files.config.v1", {"default_storage": pool.id}
        )
      original = None
      try:
        data = uuid4().bytes
        original, reused = await upload_file(data, "example.txt", "text/plain")
        assert original.storage == member.id and not reused
        duplicate, reused = await upload_file(data, "example.txt", "text/plain")
        assert duplicate.id == original.id and reused and len(drive.files) == 1
        with pytest.raises(RuntimeError, match="aborted"):
          async with graph_uow() as graph:
            files = await store_members(
              graph, [ZipMember("a", b"first"), ZipMember("b", b"second")]
            )
            assert [f.filename for f in files] == ["a", "b"]
            assert all(f.storage == member.id for f in files)
            assert len(drive.files) == 3
            raise RuntimeError("aborted")
        assert len(drive.files) == 1
      finally:
        async with graph_uow() as graph:
          if original is not None and original.id is not None:
            await graph.blocks.delete(original.id)
          record = await graph.configuration.get(FILE_CONFIG_KEY)
          assert record
          await graph.configuration.delete(record)
        with TestSession() as db:
          db.delete(pool)
          db.delete(member)
          db.commit()

  async_runner.run(run())
