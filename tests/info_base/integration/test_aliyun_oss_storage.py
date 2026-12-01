"""Exercise native OSS request and byte lifecycle behavior over loopback HTTP."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from uuid import UUID

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.business.info_base.storage import StorageManager, aliyun_oss
from inkcre_core.business.info_base.storage.aliyun_oss import AliyunOSSStorage
from inkcre_core.business.info_base.storage.http import StorageContentTooLargeError
from inkcre_core.business.info_base.storage.remote import StorageRequestError
from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.schemas.info_base.storage import StorageModel


class _LoopbackOSS:
  def __init__(self) -> None:
    self.objects: dict[str, bytes] = {}
    self.requests: list[str] = []
    self.chunked_get = False

  async def handle(self, request: web.Request) -> web.StreamResponse:
    self.requests.append(request.method)
    assert request.path.startswith("/dogfood/probe/")
    pointer = request.path.removeprefix("/dogfood/probe/")
    uuid = UUID(pointer)
    assert str(uuid) == pointer and uuid.version == 4
    authorization = request.headers["Authorization"]
    assert authorization.startswith("OSS4-HMAC-SHA256 Credential=test-id/")
    assert "/cn-hongkong/oss/aliyun_v4_request" in authorization

    match request.method:
      case "PUT":
        assert request.headers["x-oss-forbid-overwrite"] == "true"
        assert "If-Match" not in request.headers
        assert "If-None-Match" not in request.headers
        if pointer in self.objects:
          return web.Response(
            status=409,
            content_type="application/xml",
            text="<Error><Code>FileAlreadyExists</Code></Error>",
          )
        self.objects[pointer] = await request.read()
        return web.Response()
      case "GET":
        if pointer not in self.objects:
          return web.Response(
            status=404,
            content_type="application/xml",
            text="<Error><Code>NoSuchKey</Code></Error>",
          )
        content = self.objects[pointer]
        if self.chunked_get:
          response = web.StreamResponse()
          await response.prepare(request)
          await response.write(content)
          await response.write_eof()
          return response
        return web.Response(body=content)
      case "DELETE":
        self.objects.pop(pointer, None)
        return web.Response(status=204)
      case _:
        raise AssertionError(f"Unexpected OSS HTTP method {request.method}")


@asynccontextmanager
async def _serve_oss(
  monkeypatch: pytest.MonkeyPatch, *, max_bytes: int = 64
) -> AsyncGenerator[tuple[AliyunOSSStorage, _LoopbackOSS], None]:
  oss = _LoopbackOSS()
  app = web.Application()
  app.router.add_route("*", "/{path:.*}", oss.handle)
  storage = StorageManager.from_record(
    StorageModel(
      id=1,
      type="aliyun_oss",
      config={
        "bucket": "test-bucket",
        "region": "cn-hongkong",
        "prefix": "dogfood/probe",
        "access_key_id": "test-id",
        "secret_access_key": "test-secret",
        "max_bytes": max_bytes,
      },
    )
  )
  assert isinstance(storage, AliyunOSSStorage)
  assert str(storage._endpoint) == "https://test-bucket.oss-cn-hongkong.aliyuncs.com"
  async with TestServer(app, host="127.0.0.1") as server:
    monkeypatch.setattr(storage, "_endpoint", server.make_url("/").origin())
    yield storage, oss


def test_aliyun_oss_round_trip(monkeypatch, async_runner):
  async def run():
    async with _serve_oss(monkeypatch) as (storage, oss), AsyncSession() as session:
      repository = StorageRepository(session)
      content = b"\x00original\xff"
      pointer = await storage.create_content(content, repository)
      assert await storage.read_content(pointer, repository) == content
      with pytest.raises(NotImplementedError):
        await storage.update_content(pointer, b"replacement", repository)
      with pytest.raises(ValueError):
        await storage.get_raw_content("../outside")
      assert await storage.delete_content(pointer, repository)
      assert await storage.delete_content(pointer, repository)
      with pytest.raises(LookupError):
        await storage.get_raw_content(pointer)
      assert oss.requests == ["PUT", "GET", "DELETE", "DELETE", "GET"]

  async_runner.run(run())


def test_aliyun_oss_rejects_duplicate_creation(monkeypatch, async_runner):
  async def run():
    async with _serve_oss(monkeypatch) as (storage, oss):
      pointer = await storage.write_content(b"original", None)
      monkeypatch.setattr(aliyun_oss, "uuid4", lambda: UUID(pointer))
      with pytest.raises(StorageRequestError, match="HTTP 409"):
        await storage.write_content(b"collision", None)
      assert await storage.get_raw_content(pointer) == b"original"
      assert oss.requests == ["PUT", "PUT", "GET"]

  async_runner.run(run())


def test_aliyun_oss_discards_only_unadopted_objects(monkeypatch, async_runner):
  async def run():
    async with _serve_oss(monkeypatch) as (storage, oss), AsyncSession() as session:
      async with storage.prepare_write(b"discard"):
        assert list(oss.objects.values()) == [b"discard"]
      assert not oss.objects

      with pytest.raises(RuntimeError, match="commit response lost"):
        async with storage.prepare_write(b"") as pointer_for:
          pointer = await pointer_for(StorageRepository(session))
          raise RuntimeError("commit response lost")
      assert await storage.get_raw_content(pointer) == b""
      assert oss.requests == ["PUT", "DELETE", "PUT", "GET"]

  async_runner.run(run())


def test_aliyun_oss_bounds_uploads_and_downloads(monkeypatch, async_runner):
  async def run():
    async with _serve_oss(monkeypatch, max_bytes=4) as (storage, oss):
      with pytest.raises(StorageContentTooLargeError):
        await storage.write_content(b"12345", None)
      assert not oss.requests

      pointer = await storage.write_content(b"1234", None)
      assert await storage.get_raw_content(pointer) == b"1234"
      oss.objects[pointer] = b"12345"
      with pytest.raises(StorageContentTooLargeError):
        await storage.get_raw_content(pointer)
      oss.chunked_get = True
      with pytest.raises(StorageContentTooLargeError):
        await storage.get_raw_content(pointer)

  async_runner.run(run())
