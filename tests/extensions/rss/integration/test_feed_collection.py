"""Real RSS/Atom HTTP doubles collected through PostgreSQL source jobs."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer
import fastapi
import httpx
import pytest
import pydantic
import sqlmodel

from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SOURCE_COLLECT_JOB_TYPE, SourceManager
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.source import SourceModel
from tests.jobs import run_source_job
from tests.database import (
  TestSession,
  read_block,
  required_id,
  read_relations,
  seed_block,
  seed_relation,
)
from extensions.rss import Extension
from extensions.rss.api import register_api
from extensions.rss.reconcile import (
  CONTENT_RELATION,
  ENCLOSURE_RELATION,
  ENCLOSURE_RESOLVER_ID,
  FEED_ITEM_RESOLVER_ID,
  FEED_RELATION,
  FEED_RESOLVER_ID,
  FULL_TEXT_RELATION,
  FeedGraphIntegrityError,
  FeedGraphReconciler,
  ItemMetadata,
)
from extensions.rss.schema import (
  CanonicalEnclosure,
  CanonicalFeed,
  CanonicalFeedItem,
  FeedSourceConfig,
)


pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]

ASSETS = Path(__file__).parents[3] / "assets" / "semantic-content"


@pytest.fixture(scope="module", autouse=True)
def _generated_semantic_content_assets(semantic_content_assets: Path) -> None:
  assert semantic_content_assets == ASSETS


class FeedHTTPDouble(TestServer):
  def __init__(self):
    self.rss_revision = 1
    self.rss_etag = '"rss-v1"'
    self.omit_first_rss_item = False
    self.atom_returns_wrong_family = True
    self.feed_requests = 0
    self.article_requests = 0
    self.enclosure_requests = 0
    self.webdav_objects: dict[str, bytes] = {}
    self._webdav_uploads_arrived = asyncio.Event()
    app = web.Application()
    app.router.add_get("/rss.xml", self._rss)
    app.router.add_get("/rss-alt.xml", self._rss)
    app.router.add_get("/rss-no-self.xml", self._rss)
    app.router.add_get("/atom.xml", self._atom)
    app.router.add_get("/articles/{name}", self._article)
    app.router.add_get("/media/{name}", self._enclosure)
    app.router.add_route("*", "/webdav/{key}", self._webdav)
    super().__init__(app)

  @property
  def base_url(self) -> str:
    return str(self.make_url(""))

  def _rss_body(self, *, include_self: bool = True) -> str:
    updated_title = "First article updated" if self.rss_revision > 1 else "First article"
    first_item = (
      ""
      if self.omit_first_rss_item
      else f"""
        <item>
          <guid isPermaLink="false">rss-guid-1</guid>
          <title>{updated_title}</title>
          <link>/articles/first</link>
          <description><![CDATA[<p>Feed-authored summary.</p>]]></description>
          <pubDate>Sat, 01 Aug 2026 08:00:00 +0000</pubDate>
          <enclosure url="/media/image.png" type="image/png" length="1234"/>
          <enclosure url="/media/audio.wav" type="audio/wav" length="1234"/>
          <enclosure url="/media/video.mp4" type="video/mp4" length="1234"/>
          <enclosure url="/media/document.pdf" type="application/pdf" length="1234"/>
          <enclosure url="/media/book.epub" type="application/epub+zip" length="1234"/>
          <enclosure url="/media/archive.zip" type="application/zip" length="1234"/>
          <enclosure url="/media/unknown.bin"
                     type="application/x-inkcre-unknown" length="1234"/>
        </item>"""
    )
    new_item = (
      f"""
      <item>
        <guid isPermaLink="false">rss-guid-2</guid>
        <title>Second article</title>
        <link>{self.base_url}/articles/second</link>
        <description>Second feed summary.</description>
        <pubDate>Sun, 02 Aug 2026 08:00:00 +0000</pubDate>
      </item>"""
      if self.rss_revision > 1
      else ""
    )
    self_link = (
      f'<atom:link rel="self" href="{self.base_url}/rss.xml" type="application/rss+xml"/>'
      if include_self
      else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
      <channel>
        <title>RSS Integration Feed</title>
        <link>{self.base_url}/home</link>
        {self_link}
        <description>Protocol-authored feed description.</description>
        {first_item}
        <item>
          <title>Unidentified historical item</title>
          <description>
            Its authored time is used only as a later admission cutoff.
          </description>
          <pubDate>Mon, 15 Jan 2024 12:00:00 +0000</pubDate>
        </item>
        <item></item>
        {new_item}
      </channel>
    </rss>"""

  def _atom_body(self) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <id>tag:example.test,2026:feed</id>
      <title>Atom Integration Feed</title>
      <updated>2026-08-02T08:00:00Z</updated>
      <link rel="self" href="{self.base_url}/atom.xml" type="application/atom+xml"/>
      <link rel="alternate" href="{self.base_url}/atom-home"/>
      <entry>
        <id>tag:example.test,2026:item-1</id>
        <title>Atom item</title>
        <updated>2026-08-02T08:00:00Z</updated>
        <link rel="alternate" href="/articles/atom"/>
        <link rel="enclosure" href="/media/image.png"
              type="application/pdf" length="1234" title="Atom image"/>
        <summary type="html">&lt;p&gt;Atom feed summary.&lt;/p&gt;</summary>
      </entry>
    </feed>"""

  async def _rss(self, request: web.Request) -> web.Response:
    self.feed_requests += 1
    if request.headers.get("If-None-Match") == self.rss_etag:
      return web.Response(status=304, headers={"ETag": self.rss_etag})
    return web.Response(
      text=self._rss_body(include_self=request.path != "/rss-no-self.xml"),
      content_type="application/rss+xml",
      headers={"ETag": self.rss_etag, "Last-Modified": "Sun, 02 Aug 2026 08:00:00 GMT"},
    )

  async def _atom(self, _request: web.Request) -> web.Response:
    self.feed_requests += 1
    body = self._rss_body() if self.atom_returns_wrong_family else self._atom_body()
    return web.Response(body=body.encode(), content_type="application/xml")

  async def _article(self, request: web.Request) -> web.Response:
    self.article_requests += 1
    name = request.match_info["name"]
    return web.Response(
      text=f"""<!doctype html><html><body><nav>Navigation</nav><article>
      <h1>{name.title()} full article</h1>
      <p>This is the independently fetched main text for {name}.</p>
      </article></body></html>""",
      content_type="text/html",
    )

  async def _enclosure(self, request: web.Request) -> web.Response:
    self.enclosure_requests += 1
    name = request.match_info["name"]
    content_type = (
      "image/png" if name in {"document.pdf", "image.png"} else "application/octet-stream"
    )
    return web.Response(
      body=(ASSETS / name).read_bytes(),
      content_type=content_type,
    )

  async def _webdav(self, request: web.Request) -> web.Response:
    key = request.match_info["key"]
    if request.method == "PUT":
      self.webdav_objects[key] = await request.read()
      if len(self.webdav_objects) == 2:
        self._webdav_uploads_arrived.set()
      await asyncio.wait_for(self._webdav_uploads_arrived.wait(), timeout=15)
      return web.Response(status=201)
    if request.method == "DELETE":
      self.webdav_objects.pop(key, None)
      return web.Response(status=204)
    return web.Response(body=self.webdav_objects[key])


def _create_source(source_type: str, config: FeedSourceConfig) -> int:
  source = SourceModel(
    type=source_type, nickname="rss-integration-test", config=config.model_dump(mode="json")
  )
  with TestSession() as db, db.begin():
    db.add(source)
  return required_id(source.id)


def _set_feed_url(source_id: int, url: str) -> None:
  with TestSession() as db, db.begin():
    source = db.get_one(SourceModel, source_id)
    source.config = {**source.config, "feed_url": url}


def _counts(*, created=0, updated=0, unchanged=0, skipped=0):
  return {
    "created": created,
    "updated": updated,
    "unchanged": unchanged,
    "skipped": skipped,
  }


_run_job = partial(run_source_job, SOURCE_COLLECT_JOB_TYPE)


def _feed_roots(source_id: int) -> list[tuple[BlockModel, CanonicalFeed]]:
  with TestSession() as db_session:
    matches = []
    for block in db_session.exec(
      sqlmodel.select(BlockModel).where(BlockModel.resolver == FEED_RESOLVER_ID)
    ).all():
      canonical = CanonicalFeed.model_validate_json(block.content)
      if canonical.source_instance_id == source_id:
        matches.append((block, canonical))
  return matches


def _feed_items(feed_block_id: int) -> list[tuple[BlockModel, CanonicalFeedItem]]:
  with TestSession() as db:
    members = read_relations(
      feed_block_id, include_out=False, content=FEED_RELATION, db_session=db
    )
    items = []
    for link in members:
      block = db.get_one(BlockModel, link.from_block_id)
      items.append((block, CanonicalFeedItem.model_validate_json(block.content)))
    return items


@pytest.fixture
async def materialize():
  api = fastapi.FastAPI()
  router = fastapi.APIRouter(prefix="/rss")
  register_api(router)
  api.include_router(router)
  async with httpx.AsyncClient(
    transport=httpx.ASGITransport(app=api), base_url="http://test"
  ) as client:

    async def post(ids: list[int], **options):
      response = await client.post(
        "/rss/enclosures/materialize", json={"enclosure_block_ids": ids, **options}
      )
      assert response.status_code == 200, response.text
      return response.json()["results"]

    yield post


@pytest.fixture
async def server(feed_runtime):
  async with FeedHTTPDouble() as http:
    yield http


async def test_rss_collection_reconciliation_watermark_conditional_and_manual_enclosure(
  server, create_storage, materialize
):
  source_id = _create_source(
    "extensions.rss.rss.Source",
    FeedSourceConfig(feed_url=f"{server.base_url}/rss.xml"),
  )

  first_job = await JobManager.create(
    SOURCE_COLLECT_JOB_TYPE,
    {"source": source_id, "config": {}},
  )
  assert first_job.id is not None
  claims = await asyncio.gather(
    JobManager.run(first_job.id),
    JobManager.run(first_job.id),
  )
  assert sorted(claims) == [False, True]
  with TestSession() as db:
    first_job = db.get_one(JobModel, first_job.id)
  assert first_job.status == JobStatus.FINISHED
  assert first_job.state["items"] == _counts(created=2)
  assert any(item["code"] == "malformed_item" for item in first_job.state["diagnostics"])
  assert server.feed_requests == 1

  ((feed_block, feed),) = _feed_roots(source_id)
  assert feed.family == "rss"
  assert feed.declared_self_url == f"{server.base_url}/rss.xml"
  assert feed_block.id is not None
  items = _feed_items(feed_block.id)
  assert len(items) == 2
  exact_item = next(item for item in items if item[1].source_native_id == "rss-guid-1")
  exact_item_id = exact_item[0].id
  assert exact_item_id is not None
  full_text = read_relations(exact_item_id, include_in=False, content=FULL_TEXT_RELATION)
  assert len(full_text) == 1
  assert "independently fetched main text" in (
    await ResolverManager.get(exact_item[0]).get_text(materialize_missing=False) or ""
  )

  not_modified_job = await _run_job(source_id)
  assert not_modified_job.state["not_modified"] is True
  assert len(_feed_items(feed_block.id)) == 2

  server.rss_revision = 2
  server.rss_etag = '"rss-v2"'
  update_job = await _run_job(source_id)
  assert update_job.state["items"] == _counts(created=1, updated=1, skipped=1)
  updated = _feed_items(feed_block.id)
  assert len(updated) == 3
  updated_item = next(item for item in updated if item[1].source_native_id == "rss-guid-1")
  assert updated_item[0].id == exact_item_id
  assert updated_item[1].title == "First article updated"

  enclosure_relations = read_relations(
    exact_item_id, include_in=False, content=ENCLOSURE_RELATION
  )
  assert len(enclosure_relations) == 7
  enclosure_ids: dict[str, int] = {}
  for relation in enclosure_relations:
    enclosure_block = read_block(relation.to_block_id)
    assert enclosure_block is not None
    enclosure = CanonicalEnclosure.model_validate_json(enclosure_block.content)
    enclosure_ids[enclosure.url.rsplit("/", 1)[-1]] = relation.to_block_id
  expected_resolvers = {
    "image.png": "core.image.v1",
    "audio.wav": "core.audio.v1",
    "video.mp4": "core.video.v1",
    "document.pdf": "core.pdf.v1",
    "book.epub": "core.epub.v1",
    "archive.zip": "core.zip.v1",
    "unknown.bin": "core.file.v1",
  }
  webdav_storage_id = create_storage(
    "webdav", endpoint=f"{server.base_url}/webdav", username="fixture", password="fixture"
  )
  pool_id = create_storage("writable_pool", storage_ids=[webdav_storage_id])

  for name, storage_id in (("image.png", -4), ("unknown.bin", pool_id)):
    (first,), (second,) = await asyncio.gather(
      materialize([enclosure_ids[name]], target_storage_id=storage_id),
      materialize([enclosure_ids[name]], target_storage_id=storage_id),
    )
    assert {first["status"], second["status"]} == {"created", "existing"}
    assert first["content_block_id"] == second["content_block_id"]

  results = await materialize(
    [*(enclosure_ids[name] for name in expected_resolvers), 2_147_000_000]
  )
  assert [result["resolver_id"] for result in results[:-1]] == list(
    expected_resolvers.values()
  )
  assert results[-1]["status"] == "failed"
  for name in expected_resolvers:
    content_relations = read_relations(
      enclosure_ids[name], include_in=False, content=CONTENT_RELATION
    )
    assert len(content_relations) == 1
    content_block = read_block(content_relations[0].to_block_id)
    assert content_block is not None
    expected_bytes = (ASSETS / name).read_bytes()
    assert await content_block.get_hydrated_content() == expected_bytes
    if name == "unknown.bin":
      assert content_block.storage == webdav_storage_id
      assert server.webdav_objects == {content_block.content: expected_bytes}
    assert await ResolverManager.get(content_block).get_solved_content() is not None

  server.rss_etag = '"rss-v3"'
  replay_job = await _run_job(source_id)
  assert replay_job.state["items"] == _counts(unchanged=2, skipped=1)

  assert (
    replay_job.state["primary_item_block_ids"] == update_job.state["primary_item_block_ids"]
  )

  server.omit_first_rss_item = True
  server.rss_etag = '"rss-v4"'
  await _run_job(source_id)
  assert len(_feed_items(feed_block.id)) == 3

  alternate_feed_url = f"{server.base_url}/rss-alt.xml"
  _set_feed_url(source_id, alternate_feed_url)
  changed_url_job = await _run_job(source_id)
  assert changed_url_job.state.get("not_modified") is not True
  assert len(_feed_items(feed_block.id)) == 3
  with TestSession() as db_session:
    state = db_session.get_one(SourceModel, source_id).state
    assert state["snapshot_configured_url"] == alternate_feed_url
    assert state["snapshot_feed_block_id"] == feed_block.id

  before_scheduled = server.feed_requests
  await _run_job(source_id)
  assert server.feed_requests == before_scheduled + 1

  no_self_feed_url = f"{server.base_url}/rss-no-self.xml"
  _set_feed_url(source_id, no_self_feed_url)
  await _run_job(source_id)
  roots_after_identity_change = _feed_roots(source_id)
  assert len(roots_after_identity_change) == 2
  with TestSession() as db_session:
    new_state = db_session.get_one(SourceModel, source_id).state
    assert new_state["snapshot_feed_block_id"] != feed_block.id

  discard_source_id = _create_source(
    "extensions.rss.rss.Source",
    FeedSourceConfig(
      feed_url=f"{server.base_url}/rss.xml",
      fetch_full_text=False,
      unidentified_item_behavior="discard",
    ),
  )
  discard_job = await _run_job(discard_source_id)
  assert discard_job.state["items"] == _counts(created=1, skipped=1)

  # The second article now has two membership edges. The first article must
  # commit, but the failed round cannot advance the subscription checkpoint.
  server.omit_first_rss_item = False
  server.rss_etag = '"rss-v5"'
  feed_id = discard_job.state["feed"]["block_id"]
  (second_id,) = discard_job.state["primary_item_block_ids"]
  duplicate = seed_relation(second_id, feed_id, FEED_RELATION)
  failed = await _run_job(discard_source_id, expected=JobStatus.FAILED)
  assert failed.state["items"]["created"] == 1
  assert failed.state["diagnostics"][-1]["code"] == "primary_persistence_failed"
  with TestSession() as db, db.begin():
    assert db.get_one(SourceModel, discard_source_id).state["etag"] == '"rss-v4"'
    db.delete(duplicate)
  retry = await _run_job(discard_source_id)
  assert retry.state["items"] == _counts(unchanged=2, skipped=1)


async def test_atom_family_failure_and_automatic_enclosure_materialization(server):
  source_id = _create_source(
    "extensions.rss.atom.Source",
    FeedSourceConfig(
      feed_url=f"{server.base_url}/atom.xml",
      fetch_full_text=False,
      download_enclosures=True,
    ),
  )

  await _run_job(source_id, expected=JobStatus.FAILED)
  with TestSession() as db_session:
    source = db_session.get_one(SourceModel, source_id)
    assert source.state == {}

  server.atom_returns_wrong_family = False
  await _run_job(source_id)
  ((feed_block, feed),) = _feed_roots(source_id)
  assert feed.family == "atom"
  assert feed_block.id is not None
  ((item, _),) = _feed_items(feed_block.id)
  item_id = required_id(item.id)
  assert not read_relations(item_id, include_in=False, content=FULL_TEXT_RELATION)
  enclosure = read_relations(item_id, include_in=False, content=ENCLOSURE_RELATION)
  assert len(enclosure) == 1
  content = read_relations(
    enclosure[0].to_block_id, include_in=False, content=CONTENT_RELATION
  )
  assert len(content) == 1
  semantic = read_block(content[0].to_block_id)
  assert semantic is not None
  assert semantic.resolver == "core.image.v1"
  assert await semantic.get_hydrated_content() == (ASSETS / "image.png").read_bytes()

  requests_before_invalid_job = server.feed_requests
  with pytest.raises(pydantic.ValidationError, match="config.full"):
    await _run_job(source_id, {"full": True})
  assert server.feed_requests == requests_before_invalid_job


async def test_replay_rechecks_membership_and_edits_between_item_commits():
  feed = seed_block(BlockForm(resolver=FEED_RESOLVER_ID, content="{}"))
  feed_id = feed.id
  assert feed_id is not None
  first = CanonicalFeedItem(source_native_id="1", source_native_id_kind="rss_guid")
  second = CanonicalFeedItem(alternate_url="https://example.org/2")
  by_digest: dict[str, ItemMetadata] = {}

  async def replay(item: CanonicalFeedItem):
    return await FeedGraphReconciler.reconcile_item(feed_id, item, (), by_digest=by_digest)

  first_id = (await replay(first)).block_id
  second_id = (await replay(second)).block_id
  for document, resolver, reason in [
    (first.model_dump_json(), FEED_ITEM_RESOLVER_ID, "duplicate exact item identity"),
    ('{"title":"bad","authors":42}', FEED_ITEM_RESOLVER_ID, "invalid canonical content"),
    # The original content digest must not conceal a switch of resolver.
    (second.model_dump_json(), "core.text.v1", "exact item root"),
  ]:
    with TestSession() as db, db.begin():
      block = db.get_one(BlockModel, second_id)
      block.content, block.resolver = document, resolver
    with pytest.raises(FeedGraphIntegrityError, match=reason):
      await replay(first)

  with TestSession() as db, db.begin():
    db.delete(db.get_one(BlockModel, second_id))
  assert (await replay(first)).block_id == first_id


async def test_materialize_preserves_missing_targets_and_per_item_results(materialize):
  Extension._init_resolvers()
  content = CanonicalEnclosure(
    family="rss", url="https://example.org/file"
  ).model_dump_json()
  form = BlockForm(resolver=ENCLOSURE_RESOLVER_ID, content=content)
  valid, broken = seed_block(form), seed_block(form)
  child = seed_block(BlockForm(resolver="core.file.v1", content="file"))
  assert valid.id is not None and broken.id is not None and child.id is not None

  batch = [valid.id, broken.id, valid.id]
  seed_relation(valid.id, child.id, CONTENT_RELATION)
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlmodel.insert(RelationModel).values(
        from_block_id=broken.id, to_block_id=None, content=CONTENT_RELATION
      )
    )
  rows = await materialize(batch)
  assert [row["status"] for row in rows] == ["existing", "failed", "existing"]
  assert rows[0] == rows[2] and rows[0]["content_block_id"] == child.id
  assert "content child is missing" in rows[1]["error"]
  seed_relation(broken.id, child.id, CONTENT_RELATION)
  assert "more than one" in (await materialize(batch))[1]["error"]

  from extensions.rss.resolver import EnclosureResolver

  retained = ResolverManager.get(valid)
  assert isinstance(retained, EnclosureResolver)
  with TestSession() as db, db.begin():
    db.get_one(BlockModel, valid.id).content = "{}"
  with pytest.raises(pydantic.ValidationError):
    await retained.materialize_content(target_storage_id=-4)
  assert (await materialize(batch))[0]["status"] == "failed"

  with mock.patch.dict(ResolverManager.RESOLVER_CLS):
    del ResolverManager.RESOLVER_CLS[ENCLOSURE_RESOLVER_ID]

    class Replacement(EnclosureResolver, rso_type=ENCLOSURE_RESOLVER_ID):
      async def materialize_content(self, *, target_storage_id: int):
        raise RuntimeError(f"replacement received {target_storage_id}")

    replaced = await materialize(batch)
    assert [row["error"] for row in replaced] == ["replacement received -4"] * 3


@pytest.fixture
async def feed_runtime(job_execution):
  register_core_resolvers()
  Extension._init_resolvers()
  Extension._init_sources()
  await SourceManager.sync_source_types_async()
  await JobManager.sync_job_types()
  await StorageManager.setup_builtin_storages_async()


async def test_late_not_modified_response_preserves_newer_checkpoint(feed_runtime):
  from extensions.rss.http import HTTPBytesResponse
  from extensions.rss.schema import FeedSourceState

  url = "https://example.org/subscription"
  source_id = _create_source("extensions.rss.rss.Source", FeedSourceConfig(feed_url=url))
  observed = FeedSourceState(snapshot_configured_url=url, etag='"old"').model_dump(
    mode="json"
  )
  advanced = {
    **observed,
    "etag": '"new"',
    "last_successful_contentful_snapshot_observed_at": "2026-02-01T00:00:00Z",
  }

  async def delayed_response(request_url, *, options, etag, last_modified):
    assert request_url == url and etag == observed["etag"]
    with TestSession() as db, db.begin():
      db.get_one(SourceModel, source_id).state = advanced
    return HTTPBytesResponse(304, b"", url, etag, last_modified, None, {})

  with TestSession() as db, db.begin():
    db.get_one(SourceModel, source_id).state = observed
  with mock.patch("extensions.rss.service.fetch_http_bytes", delayed_response):
    job = await _run_job(source_id)
  assert job.state["not_modified"]
  with TestSession() as db:
    assert db.get_one(SourceModel, source_id).state == advanced


@pytest.fixture
def replay_feed(server):
  from extensions.rss.http import HTTPBytesResponse

  url = f"{server.base_url}/feed"
  source_id = _create_source(
    "extensions.rss.rss.Source", FeedSourceConfig(feed_url=url, fetch_full_text=False)
  )

  async def collect(
    download: bool,
    *,
    attached: tuple[int, ...] = (),
    text: bool = False,
    changed: int | None = None,
  ) -> JobModel:
    items = "".join(
      f'<item><guid isPermaLink="false">{i}</guid><title>Item {i}</title>'
      + f"<link>{url}/article/{i}{'-edited' if i == changed else ''}</link>"
      + (
        f'<enclosure url="{url}/{i}" type="image/png" length="42"/>'
        if i in attached
        else ""
      )
      + "</item>"
      for i in range(8)
    )
    body = f'<rss version="2.0"><channel><title>Feed</title>{items}</channel></rss>'
    response = HTTPBytesResponse(
      200,
      body.encode(),
      url,
      None,
      None,
      "application/rss+xml",
      {"content-type": "application/rss+xml"},
    )
    with mock.patch("extensions.rss.service.fetch_http_bytes", return_value=response):
      job = await _run_job(
        source_id, {"download_enclosures": download, "fetch_full_text": text}
      )
    return job

  return url, collect


async def test_enclosures_moved_during_download_are_rechecked(replay_feed):
  url, collect = replay_feed
  requested: list[str] = []

  async def download(media_url: str, *, options):
    requested.append(media_url)
    # The unexpected download at index 3 must invalidate the prefetched index 4.
    moves = {f"{url}/2": (7, 3), f"{url}/7": (4, 6)}
    if media_url in moves:
      old, new = moves[media_url]
      with TestSession() as db, db.begin():
        (edge,) = read_relations(ids[old], content=ENCLOSURE_RELATION, db_session=db)
        edge.from_block_id = ids[new]
    raise TimeoutError("simulated download failure")

  ids = (await collect(False)).state["primary_item_block_ids"]
  with mock.patch("extensions.rss.enrichment.fetch_http_bytes", download):
    job = await collect(True, attached=(2, 4, 7))
  assert requested == [f"{url}/2", f"{url}/7", f"{url}/4"]
  assert [d["item_index"] for d in job.state["diagnostics"]] == [2, 3, 6]
  assert job.state["enrichment"]["results"]["failed"] == 3


async def test_full_text_rechecks_unexpected_gaps_after_external_reads(replay_feed):
  url, collect = replay_feed
  ids = (await collect(False)).state["primary_item_block_ids"]
  with TestSession() as db, db.begin():
    child = seed_block(BlockForm(resolver="core.text.v1", content="cached"), db)
    assert child.id is not None
    for key in ids:
      seed_relation(key, child.id, FULL_TEXT_RELATION, db)

  cached = await collect(False, text=True)
  assert cached.state["enrichment"]["results"]["full_text_existing"] == len(ids)

  requested: list[str] = []

  async def fetch(article_url: str, *, options):
    # The changed URL forces a read at 1. The gap at 3 was not predictable,
    # and a second removal must invalidate the batch containing 5.
    requested.append(article_url)
    if len(requested) <= 2:
      with TestSession() as db, db.begin():
        key = ids[2 * len(requested) + 1]
        (edge,) = read_relations(key, content=FULL_TEXT_RELATION, db_session=db)
        db.delete(edge)
    raise TimeoutError("article unavailable")

  with mock.patch("extensions.rss.enrichment.fetch_http_bytes", fetch):
    job = await collect(False, text=True, changed=1)
  assert requested == [f"{url}/article/{key}" for key in ("1-edited", "3", "5")]
  assert [d["item_index"] for d in job.state["diagnostics"]] == [1, 3, 5]
  assert job.state["enrichment"]["results"]["full_text_existing"] == 5

  with TestSession() as db, db.begin():
    seed_relation(ids[0], child.id, FULL_TEXT_RELATION, db)
    db.connection().execute(
      sqlmodel.insert(RelationModel).values(
        from_block_id=ids[3], to_block_id=None, content=FULL_TEXT_RELATION
      )
    )
    seed_relation(ids[5], child.id, FULL_TEXT_RELATION, db)
  duplicate = await collect(False, text=True, changed=1)
  (error,) = duplicate.state["diagnostics"]
  assert error["item_index"] == 0 and "more than one" in error["message"]
  assert duplicate.state["enrichment"]["results"]["full_text_existing"] == 7


async def test_repeated_enclosure_urls_keep_distinct_metadata_on_replay():
  feed = seed_block(BlockForm(resolver=FEED_RESOLVER_ID, content="{}"))
  assert feed.id is not None
  item = CanonicalFeedItem(source_native_id="1", source_native_id_kind="rss_guid")

  async def replay(*titles: str) -> dict[int, str | None]:
    attachments = tuple(
      CanonicalEnclosure(family="rss", url="https://example.org/file", title=title)
      for title in titles
    )
    result = await FeedGraphReconciler.reconcile_item(feed.id, item, attachments)
    links = read_relations(result.block_id, content=ENCLOSURE_RELATION)
    with TestSession() as db:
      return {
        link.to_block_id: CanonicalEnclosure.model_validate_json(
          db.get_one(BlockModel, link.to_block_id).content
        ).title
        for link in links
      }

  original = await replay("one", "two")
  assert set(original.values()) == {"one", "two"}
  updated = await replay("three", "four")
  assert updated.keys() == original.keys()
  assert set(updated.values()) == {"three", "four"}
  single = await replay("five")
  assert single.keys() < original.keys() and list(single.values()) == ["five"]
  assert await replay() == {}
  (owner,) = read_relations(feed.id, content=FEED_RELATION)
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlmodel.insert(RelationModel).values(
        from_block_id=owner.from_block_id, to_block_id=None, content=ENCLOSURE_RELATION
      )
    )
  with pytest.raises(FeedGraphIntegrityError, match="exact metadata"):
    await replay()
