"""Exercise WebDAV updates through the storage driver over loopback HTTP."""

import asyncio
from hashlib import sha256
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import BaseTestServer, TestServer
from sqlalchemy.ext.asyncio import AsyncSession

from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.info_base.storage.webdav import WebDAVStorage
from inkcre_core.persistence.info_base.storage import StorageRepository
from inkcre_core.schemas.info_base.storage import StorageModel


def _storage_for(server: BaseTestServer) -> WebDAVStorage:
  storage = StorageManager.from_record(
    StorageModel(
      id=1,
      type="webdav",
      config={
        "endpoint": str(server.make_url("/dav/")),
        "username": "fixture",
        "password": "fixture-secret",
      },
    )
  )
  assert isinstance(storage, WebDAVStorage)
  return storage


def test_webdav_stale_update_preserves_newer_bytes(async_runner):
  async def run():
    pointer = str(uuid4())
    content = b"original"
    stale_put_ready = asyncio.Event()
    release_stale_put = asyncio.Event()
    stale = b"stale update"
    winner = b"\x00newer update\xff"

    async def object_request(request: web.Request) -> web.Response:
      nonlocal content
      if request.method in {"GET", "HEAD"}:
        return web.Response(
          body=content, headers={"ETag": f'"{sha256(content).hexdigest()}"'}
        )
      candidate = await request.read()
      if candidate == stale:
        stale_put_ready.set()
        await release_stale_put.wait()
      condition = request.headers["If-Match"]
      if condition not in {"*", f'"{sha256(content).hexdigest()}"'}:
        return web.Response(status=412)
      content = candidate
      return web.Response(status=204)

    app = web.Application()
    for method in ("GET", "HEAD", "PUT"):
      app.router.add_route(method, f"/dav/{pointer}", object_request)
    async with (
      TestServer(app, host="127.0.0.1") as server,
      AsyncSession() as stale_session,
      AsyncSession() as winner_session,
    ):
      storage = _storage_for(server)
      repository = StorageRepository(stale_session)
      async with asyncio.TaskGroup() as tasks:
        stale_update = tasks.create_task(storage.update_content(pointer, stale, repository))
        await asyncio.wait_for(stale_put_ready.wait(), timeout=5)
        try:
          assert await _storage_for(server).update_content(
            pointer, winner, StorageRepository(winner_session)
          )
        finally:
          release_stale_put.set()
      assert stale_update.result() is False
      assert await storage.read_content(pointer, repository) == winner

  async_runner.run(run())


@pytest.mark.parametrize("etag", [None, 'W/"weak"', "*", '"first", "second"'])
def test_webdav_update_requires_a_single_strong_etag(async_runner, etag):
  async def run():
    pointer = str(uuid4())

    async def head(_request: web.Request) -> web.Response:
      return web.Response(headers={} if etag is None else {"ETag": etag})

    app = web.Application()
    app.router.add_head(f"/dav/{pointer}", head)
    async with TestServer(app, host="127.0.0.1") as server, AsyncSession() as session:
      with pytest.raises(OSError, match="strong ETag"):
        await _storage_for(server).update_content(
          pointer, b"update", StorageRepository(session)
        )

  async_runner.run(run())


def test_index_reads_reuse_connections_without_sharing_session_state(async_runner):
  from inkcre_core.business.info_base.storage.remote import reuse_storage_reads

  async def run():
    connections = []
    authorizations = []

    async def serve(request):
      connections.append(request.transport)
      authorizations.append(request.headers["Authorization"])
      assert "Cookie" not in request.headers
      if len(connections) == 2:
        request.transport.close()
        return web.Response()
      result = web.Response(body=b"original")
      result.set_cookie("private", "do-not-forward")
      return result

    app = web.Application()
    app.router.add_get("/dav/{name}", serve)
    async with TestServer(app, host="127.0.0.1") as server:
      one = _storage_for(server)
      two = WebDAVStorage(
        StorageModel(
          id=2,
          type="webdav",
          config={
            "endpoint": str(server.make_url("/dav/")),
            "username": "other",
            "password": "other-password",
          },
        )
      )
      async with reuse_storage_reads():
        for storage in (one, two, one):
          assert await storage.get_raw_content(str(uuid4())) == b"original"
      assert await two.get_raw_content(str(uuid4())) == b"original"
    a, b, c, d, e = connections
    assert a is b and c is d and a is not c and e is not d
    assert authorizations[0] == authorizations[3] != authorizations[1]
    assert authorizations[1] == authorizations[2] == authorizations[4]

  async_runner.run(run())


def test_large_reference_is_rejected_before_the_network(async_runner):
  from inkcre_core.business.info_base.storage.dav import WebDAVPointer
  from inkcre_core.business.info_base.storage.http import StorageContentTooLargeError

  storage = WebDAVStorage(
    StorageModel(
      id=1,
      type="webdav",
      config={
        "endpoint": "https://example.invalid/dav/",
        "connection_id": "TEST",
        "max_bytes": 10,
      },
    )
  )
  pointer = WebDAVPointer(path="large", expected_size=11)
  with pytest.raises(StorageContentTooLargeError):
    async_runner.run(storage.get_raw_content(pointer.model_dump_json()))
