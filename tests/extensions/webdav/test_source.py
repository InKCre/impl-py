import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from hashlib import sha256
from xml.etree.ElementTree import Element, SubElement, tostring

import httpx
from fastapi import FastAPI
import pytest
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from yarl import URL

from extensions.webdav import Extension
from extensions.webdav.protocol import WebDAVClient, parse_listing
from inkcre_core.business.info_base.resolver.folder import (
  FolderResolver,
  CONTAINS_RELATION,
  FOLDER_RESOLVER,
)
from inkcre_core.business.info_base.storage.dav import WebDAVError, load_connection
from inkcre_core.business.info_base.storage.remote import StorageRequestError
from inkcre_core.business.info_base.files import store_file
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.source import SourceUpdateForm
from extensions.webdav.resolver import RevisionResolver
from extensions.webdav.schema import (
  REVISION_RESOLVER,
  FileRevision,
  WebDAVSourceConfig,
)
from extensions.webdav.source import Source
from inkcre_core.business.info_base.files import read_file, resolve_file
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.source import SourceCollectJobHandler, SourceManager
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.source import SourceCollectParameters


def _listing(entries):
  tree = Element("{DAV:}multistatus")
  for href, is_collection, etag, size in entries:
    response = SubElement(tree, "{DAV:}response")
    SubElement(response, "{DAV:}href").text = href
    propstat = SubElement(response, "{DAV:}propstat")
    SubElement(propstat, "{DAV:}status").text = "HTTP/1.1 200 OK"
    prop = SubElement(propstat, "{DAV:}prop")
    kind = SubElement(prop, "{DAV:}resourcetype")
    if is_collection:
      SubElement(kind, "{DAV:}collection")
    if etag is not None:
      SubElement(prop, "{DAV:}getetag").text = etag
    if size is not None:
      SubElement(prop, "{DAV:}getlastmodified").text = "Tue, 01 Sep 2026 12:00:00 GMT"
      SubElement(prop, "{DAV:}getcontentlength").text = str(size)
  return tostring(tree)


@pytest.mark.parametrize(
  "href",
  [
    "/root-other/escape.csv",
    "/root/%2e%2e/escape.csv",
    "/root/%252e%252e/escape.csv",
    "/root/a%2fb.csv",
    "/root/a%5cb.csv",
    "/root/child/a.csv",
    "//evil.example/root/a.csv",
    "https://evil.example/root/a.csv",
    "https://user:credential@example.org/root/a.csv",
    "/root/a.csv?token=value",
  ],
)
def test_dav_listing_rejects_untrusted_paths(href):
  root = URL("https://example.org/root/")
  payload = _listing([("/root/", True, None, None), (href, False, None, 10)])
  with pytest.raises(WebDAVError):
    parse_listing(payload, root, root)


def test_connection_is_scoped_to_deployment_owned_root(monkeypatch):
  monkeypatch.setenv(
    "INKCRE_WEBDAV_CONNECTION_TEST",
    json.dumps(
      {"root_url": "https://example.org/root/", "username": "test", "password": "secret"}
    ),
  )
  good = WebDAVSourceConfig(
    collection_url="https://example.org/root/child/", connection_id="TEST"
  )
  connection = load_connection(good.connection_id, good.collection_url)
  assert "secret" not in repr(connection)
  assert "password" not in good.model_dump()
  for url in (
    "https://evil.example/root/",
    "https://example.org/rootish/",
    "https://example.org/",
  ):
    with pytest.raises(WebDAVError):
      load_connection(good.connection_id, url)
  monkeypatch.setenv("INKCRE_WEBDAV_CONNECTION_TEST", '{"password":"dont-print-me"}')
  with pytest.raises(WebDAVError) as caught:
    load_connection(good.connection_id, good.collection_url)
  assert "dont-print-me" not in str(caught.value)


@asynccontextmanager
async def _fixture_server(monkeypatch):
  counts = Counter()
  remote = {
    "/root/nested/账单.csv": b"account,amount\nA,100\n",
    "/root/weak.csv": b"weak-etag",
  }

  def etag(path):
    if path == "/root/weak.csv":
      return None
    return f'"{sha256(remote[path]).hexdigest()}"'

  async def request_handler(request):
    assert request.headers["Authorization"] == encode_basic_auth(
      "fixture", "fixture-secret"
    )
    counts[(request.method, request.path)] += 1
    if request.method == "PROPFIND":
      if request.path == "/root/nested/" and "forbidden" in remote:
        return web.Response(status=403)
      assert request.headers["Depth"] == "1"
      entries: list[tuple[str, bool, str | None, int | None]] = [
        (request.path, True, None, None)
      ]
      if request.path == "/root/":
        entries.append(("/root/nested/", True, None, None))
      for path, content in remote.items():
        if path.rsplit("/", 1)[0] + "/" == request.path:
          href = URL.build(path=path).raw_path
          entries.append((href, False, etag(path), len(content)))
      return web.Response(
        status=207, body=_listing(entries), content_type="application/xml"
      )
    if request.method == "MKCOL":
      assert request.path.endswith("/") and request.headers["If-None-Match"] == "*"
      return web.Response(status=201)
    if request.method == "PUT" and "If-None-Match" in request.headers:
      assert request.headers["If-None-Match"] == "*"
      if request.path in remote:
        return web.Response(status=412)
      remote[request.path] = await request.read()
      return web.Response(status=201)
    if request.method == "DELETE" and request.path == "/root/new/":
      return web.Response(status=204 if request.headers["If-Match"] == "*" else 412)
    if request.method in ("PUT", "MOVE", "DELETE", "COPY"):
      if request.headers["If-Match"] != etag(request.path):
        return web.Response(status=412)
      if request.method == "PUT":
        remote[request.path] = await request.read()
      elif request.method == "DELETE":
        remote.pop(request.path)
      else:
        assert request.headers["Overwrite"] == "F"
        destination = URL(request.headers["Destination"]).path
        if destination in remote:
          return web.Response(status=412)
        remote[destination] = remote[request.path]
        if request.method == "MOVE":
          remote.pop(request.path)
      return web.Response(status=204)
    assert request.method == "GET"
    if request.path == "/root/redirect.csv":
      return web.Response(status=302, headers={"Location": "/outside.csv"})
    if request.path == "/outside.csv":
      pytest.fail("Client followed redirect")
    current_etag = etag(request.path)
    if current_etag and request.headers.get("If-Match") not in {None, current_etag}:
      return web.Response(status=412)
    headers = {"ETag": current_etag} if current_etag else {}
    data = remote[request.path]
    if "reused-tag" in remote:
      data += b"changed"
    return web.Response(body=data, headers=headers)

  app = web.Application()
  app.router.add_route("*", "/{path:.*}", request_handler)
  async with TestServer(app, host="127.0.0.1") as server:
    root_url = str(server.make_url("/root/"))
    monkeypatch.setenv(
      "INKCRE_WEBDAV_CONNECTION_TEST",
      json.dumps(
        {"root_url": root_url, "username": "fixture", "password": "fixture-secret"}
      ),
    )
    config = WebDAVSourceConfig(collection_url=root_url, connection_id="TEST")
    yield config, remote, counts


def test_exclusions(monkeypatch, async_runner):
  async def run():
    async with _fixture_server(monkeypatch) as (config, remote, counts):
      with pytest.raises(ValueError, match="Invalid exclude_paths"):
        WebDAVSourceConfig.model_validate({**config.model_dump(), "exclude_paths": ["["]})
      remote["/root/小 计.txt"] = b"test"
      filtered = config.model_copy(update={"exclude_paths": [r"nested/", r"小 .+\.txt$"]})
      async with WebDAVClient(filtered) as client:
        assert [e.path async for page in client.walk() for e in page] == ["weak.csv"]
      assert not counts["PROPFIND", "/root/nested/"]
      assert not filtered.excludes("other/nested/")
      assert filtered.excludes("nested/x")

  async_runner.run(run())


@pytest.mark.database
def test_reference_tree(async_runner, monkeypatch):
  async def run():
    Extension._init_resolvers()
    Extension._init_sources()
    source_type = "extensions.webdav.source.Source"
    await SourceManager.sync_source_types_async({source_type: Source})
    await StorageManager.setup_builtin_storages_async()
    async with _fixture_server(monkeypatch) as (config, remote, counts):
      record = await SourceManager.create(
        source_type, config=config.model_dump(mode="json")
      )
      assert record.id is not None
      source_id = record.id

      async def collect():
        await SourceCollectJobHandler.handle(
          JobModel(type="core.source.collect.v1"), SourceCollectParameters(source=source_id)
        )

      async def tree():
        source = await SourceManager.get(source_id)
        assert source and source.block
        async with source_uow() as uow:
          links = await uow.graph.relations.get_outgoing_blocks(
            (source.block,), CONTAINS_RELATION
          )
          return {block.resolver: block for _, block in links}

      async with source_uow() as uow:
        source = await uow.sources.get(source_id)
        assert source
        anchor = await SourceManager.ensure_block_async(source, uow)
        archive = await store_file(uow.graph, b"archive", "old.csv")
        old = await uow.graph.blocks.create(
          BlockForm(
            resolver=REVISION_RESOLVER,
            content=FileRevision(
              url="https://example.org/old.csv",
              path="old.csv",
              sha256=sha256(b"archive").hexdigest(),
            ).model_dump_json(),
          )
        )
        assert anchor.id and old.id and archive.id
        await uow.graph.relations.create(anchor.id, old.id, CONTAINS_RELATION)
        await uow.graph.relations.create(old.id, archive.id, "content")
      await asyncio.gather(collect(), collect())
      first = await tree()
      assert set(first) == {FOLDER_RESOLVER, REVISION_RESOLVER, "core.file.v1"}
      folder = first[FOLDER_RESOLVER]
      assert folder.id is not None
      assert (await FolderResolver(folder).get_solved_content()).folder.path == "nested/"
      async with source_uow() as uow:
        ((_, file),) = await uow.graph.relations.get_outgoing_blocks(
          (folder.id,), CONTAINS_RELATION
        )
        assert file.id and file.storage and file.filename == "账单.csv"
        assert (await FolderResolver(folder).get_solved_content()).members == (file.id,)
        assert (await uow.graph.storage.get(file.storage)).type == "webdav"
        assert "fixture-secret" not in repr(
          (await uow.graph.storage.get(file.storage)).config
        )
        assert json.loads(file.storage_pointer)["path"] == "nested/账单.csv"
        assert file.file_metadata and file.file_metadata.size
        assert json.loads(file.storage_pointer)["modified_at"] == "2026-09-01T12:00:00Z"
        assert not any(method != "PROPFIND" for method, _ in counts)
        assert await read_file(uow.graph, file) == remote["/root/nested/账单.csv"]
      await collect()
      assert (await tree())[FOLDER_RESOLVER].id == folder.id
      current = await SourceManager.get(source_id)
      assert current and current.state["updated"] == current.state["created"] == 0
      remote["reused-tag"] = b""
      with pytest.raises(StorageRequestError) as wrong_size:
        await file.get_hydrated_content(refresh=True)
      assert wrong_size.value.status == 412
      del remote["reused-tag"]
      remote["/root/nested/账单.csv"] = b"account,amount\nA,200\n"
      with pytest.raises(StorageRequestError) as stale:
        await file.get_hydrated_content(refresh=True)
      assert stale.value.status == 412
      remote["forbidden"] = b""
      with pytest.raises(WebDAVError, match="HTTP 403"):
        await collect()
      del remote["forbidden"]
      async with source_uow() as uow:
        unchanged = await uow.graph.blocks.get(file.id)
        assert unchanged and unchanged.content == file.content
      await collect()
      async with source_uow() as uow:
        changed = await uow.graph.blocks.get(file.id)
        assert changed and changed.content != file.content
        assert await read_file(uow.graph, changed) == remote["/root/nested/账单.csv"]
      remote.pop("/root/weak.csv")
      await SourceManager.update(
        source_id,
        SourceUpdateForm(config={**config.model_dump(), "exclude_paths": ["nested/"]}),
      )
      await collect()
      assert set(await tree()) == {REVISION_RESOLVER}
      async with source_uow() as uow:
        assert await uow.graph.blocks.get(file.id) is None
        assert (
          await RevisionResolver(old).get_solved_content()
        ).content_block_id == archive.id
        assert (
          await read_file(uow.graph, await resolve_file(uow.graph, old.id)) == b"archive"
        )
        source = await uow.sources.get(source_id)
        assert source
        await uow.sources.delete(source)
        for identity in (anchor.id, old.id, archive.id):
          await uow.graph.blocks.delete(identity)
      assert not any(m in ("DELETE", "PUT") for m, _ in counts)

  async_runner.run(run())


@pytest.mark.database
def test_peer_file_operations(async_runner, monkeypatch):
  from extensions.webdav.api import api
  from inkcre_core.business.job import JobManager

  async def run():
    Extension._init_sources()
    source_type = "extensions.webdav.source.Source"
    await SourceManager.sync_source_types_async({source_type: Source})
    await StorageManager.setup_builtin_storages_async()
    app = FastAPI()
    app.include_router(api)

    async def notify():
      pass

    monkeypatch.setattr(JobManager, "notify_worker", notify)
    async with _fixture_server(monkeypatch) as (config, remote, counts):
      record = await SourceManager.create(
        source_type, config=config.model_dump(mode="json")
      )
      assert record.id
      source_id = record.id

      async def sync():
        await Source(source_id).collect(
          JobModel(type="core.source.collect.v1"), SourceCollectParameters(source=source_id)
        )

      async def find(path):
        current = await SourceManager.get(source_id)
        assert current and current.block
        async with source_uow() as uow:
          links = await uow.graph.relations.get_outgoing_blocks(
            (current.block,), CONTAINS_RELATION
          )
          return next(block.id for _, block in links if block.filename == path)

      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=f"http://test/sources/{source_id}/"
      ) as client:
        for path in ("../a", "/file", "a//b", "%2e%2e/a", ""):
          assert (
            await client.put("file", params={"path": path}, content=b"test")
          ).status_code == 422
        assert not counts
        assert (await client.post("directory", params={"path": "new/"})).status_code == 200
        for tag, expected in (('"stale"', 412), ("*", 200)):
          result = await client.delete(
            "entry", params={"path": "new/"}, headers={"If-Match": tag}
          )
          assert result.status_code == expected
        assert (
          await client.delete(
            "entry", params={"path": "weak.csv"}, headers={"If-Match": "*"}
          )
        ).status_code == 422
        path = "新文 #1%.txt"
        params = {"path": path}
        put = await client.put("file", params=params, content=b"new")
        assert put.status_code == 200 and put.json()["refresh_job"], put.text
        await sync()
        original = await find(path)
        assert original
        assert (await client.get("file", params=params)).content == b"new"
        assert (
          await client.put("file", params=params, content=b"unsafe")
        ).status_code == 412

        async def version():
          items = (await client.get("entries")).json()
          return next(row["etag"] for row in items if row["path"] == path)

        match = {"If-Match": await version()}
        assert (
          await client.put("file", params=params, headers=match, content=b"edit")
        ).status_code == 200
        assert (
          await client.delete("entry", params=params, headers=match)
        ).status_code == 412
        assert remote["/root/" + path] == b"edit"
        transfer = {
          "path": path,
          "destination": "copy",
          "etag": await version(),
          "operation": "copy",
        }
        assert (await client.post("transfer", json=transfer)).status_code == 200
        assert (
          await client.post("transfer", json={**transfer, "operation": "move"})
        ).status_code == 412
        move = await client.post(
          "transfer", json={**transfer, "destination": "new.txt", "operation": "move"}
        )
        assert move.status_code == 200 and move.json()["refresh_job"]
        await sync()
        assert await find("new.txt") == original
        assert (
          await client.delete(
            "entry", params={"path": "copy"}, headers={"If-Match": transfer["etag"]}
          )
        ).status_code == 200
        redirect = await client.get("file", params={"path": "redirect.csv"})
        assert redirect.status_code == 502 and not counts["GET", "/outside.csv"]
        assert "secret" not in redirect.text
      await SourceManager.delete(source_id)

  async_runner.run(run())
