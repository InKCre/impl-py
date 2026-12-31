import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from hashlib import sha256
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest
from aiohttp import encode_basic_auth, web
from aiohttp.test_utils import TestServer
from yarl import URL

from extensions.webdav import Extension
from extensions.webdav.protocol import RemoteFile, WebDAVClient, parse_listing
from extensions.webdav.resolver import RevisionResolver
from extensions.webdav.schema import (
  REVISION_RESOLVER,
  CONTAINS_RELATION,
  FileRevision,
  WebDAVError,
  WebDAVSourceConfig,
  load_connection,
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
  connection = load_connection(good)
  assert "secret" not in repr(connection)
  assert "password" not in good.model_dump()
  for url in (
    "https://evil.example/root/",
    "https://example.org/rootish/",
    "https://example.org/",
  ):
    with pytest.raises(WebDAVError):
      load_connection(good.model_copy(update={"collection_url": url}))
  monkeypatch.setenv("INKCRE_WEBDAV_CONNECTION_TEST", '{"password":"dont-print-me"}')
  with pytest.raises(WebDAVError) as caught:
    load_connection(good)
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
    assert request.method == "GET"
    if request.path == "/root/redirect.csv":
      return web.Response(status=302, headers={"Location": "/outside.csv"})
    if request.path == "/outside.csv":
      pytest.fail("Client followed redirect")
    current_etag = etag(request.path)
    if current_etag and request.headers.get("If-Match") not in {None, current_etag}:
      return web.Response(status=412)
    headers = {"ETag": current_etag} if current_etag else {}
    return web.Response(body=remote[request.path], headers=headers)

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


def test_loopback_walks_nested_directories_and_refuses_redirect(async_runner, monkeypatch):
  async def run():
    async with _fixture_server(monkeypatch) as (config, remote, counts):
      remote["/root/redirect.csv"] = b"redirect"
      async with WebDAVClient(config, load_connection(config)) as client:
        files = {file.path: file async for file in client.files()}
        assert set(files) == {"nested/账单.csv", "weak.csv", "redirect.csv"}
        raw, etag = await client.get(files["nested/账单.csv"])
        assert raw == remote["/root/nested/账单.csv"]
        assert etag == files["nested/账单.csv"].etag
        with pytest.raises(WebDAVError, match="HTTP 302"):
          await client.get(files["redirect.csv"])
        assert counts["GET", "/outside.csv"] == 0
        wrong = RemoteFile(files["nested/账单.csv"].url, "nested/账单.csv", '"stale"', 5)
        with pytest.raises(WebDAVError, match="HTTP 412"):
          await client.get(wrong)
      bounded = config.model_copy(update={"max_file_bytes": 2})
      async with WebDAVClient(bounded, load_connection(bounded)) as client:
        with pytest.raises(WebDAVError, match="configured byte limit"):
          await client.get(
            RemoteFile(files["nested/账单.csv"].url, "nested/账单.csv", None, None)
          )

  async_runner.run(run())


@pytest.mark.database
def test_collect_reuses_file_snapshots_and_preserves_old_revisions(
  async_runner, monkeypatch
):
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

      async def snapshots():
        async with source_uow() as uow:
          current = await uow.sources.get(source_id)
          assert current is not None and current.block is not None
          roots = await uow.graph.relations.get_outgoing_blocks(
            (current.block,), CONTAINS_RELATION
          )
          result = {}
          for _, root in roots:
            assert root.id is not None and root.resolver == REVISION_RESOLVER
            revision = FileRevision.model_validate_json(root.content)
            file = await resolve_file(uow.graph, root.id)
            solved = await RevisionResolver(root).get_solved_content()
            assert solved.content_block_id == file.id
            assert revision.last_modified == "Tue, 01 Sep 2026 12:00:00 GMT"
            assert revision.path in await RevisionResolver(root).get_text(context="lexical")
            assert file.file_metadata is not None
            assert file.file_metadata.filename == revision.path.split("/")[-1]
            result[(revision.path, revision.sha256)] = (
              root.id,
              file.id,
              await read_file(uow.graph, file),
            )
          return result

      try:
        await collect()
        first = await snapshots()
        assert len(first) == 2
        await collect()
        assert first == await snapshots()
        assert counts["GET", "/root/nested/账单.csv"] == 1
        assert counts["GET", "/root/weak.csv"] == 2
        remote["/root/nested/账单.csv"] = b"account,amount\nA,200\n"
        await asyncio.gather(collect(), collect())
        changed = await snapshots()
        assert len(changed) == 3
        assert all(changed[key] == value for key, value in first.items())
        del remote["/root/nested/账单.csv"]
        await collect()
        assert changed == await snapshots()
        # Unreadable siblings leave an actionable job failure and keep successfully
        # collected files; a corrected retry must reuse the same snapshot.
        remote["/root/redirect.csv"] = b"redirect"
        remote["/root/weak.csv"] = b"updated"
        with pytest.raises(WebDAVError, match="1 WebDAV files could not be read"):
          await collect()
        partial = await snapshots()
        assert len(partial) == 4
        del remote["/root/redirect.csv"]
        await collect()
        assert partial == await snapshots()
      finally:
        async with source_uow() as uow:
          current = await uow.sources.get(source_id)
          if current is not None:
            anchor = current.block
            await uow.sources.delete(current)
            if anchor is not None:
              roots = await uow.graph.relations.get_outgoing_blocks(
                (anchor,), CONTAINS_RELATION
              )
              for _, root in roots:
                assert root.id is not None
                file = await resolve_file(uow.graph, root.id)
                assert file.id is not None
                await uow.graph.blocks.delete(root.id)
                await uow.graph.blocks.delete(file.id)
              await uow.graph.blocks.delete(anchor)

  async_runner.run(run())
