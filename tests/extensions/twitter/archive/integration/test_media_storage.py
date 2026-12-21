"""Save native media through the published Peer route and read it back from Storage."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.middleware import create_peer_jwt
from app.settings import settings
from extensions.twitter import Extension, media_storage
from extensions.twitter.archive_session import _issue_session_token
from extensions.twitter.model import TwitterBatch
from extensions.twitter.reconcile import _block_id, write_twitter
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.source import SourceManager
from inkcre_core.database_contract.profile import WRITE_POOL_STORAGE_TYPE
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.storage import StorageModel
from tests.database import TestSession
from tests.extensions.runtime_support import publish_extension


pytestmark = pytest.mark.database
SAVE = "/twitter/media/materialize"
PHOTO_URL = "https://pbs.twimg.com/media/Captured?format=png&name=orig"
VIDEO_URL = "https://video.twimg.com/ext_tw_video/42/pu/vid/avc1/720x1280/captured.mp4"


class CDN:
  def __init__(self):
    self.responses: dict[str, tuple[int, bytes]] = {}
    self.requested: list[str] = []
    self.two_requests: asyncio.Event | None = None

  @asynccontextmanager
  async def session(self, *, connector, timeout, auto_decompress, headers):
    assert timeout.total == 30
    assert auto_decompress is False
    assert headers["Accept-Encoding"] == "identity"
    try:
      yield self
    finally:
      await connector.close()

  @asynccontextmanager
  async def get(self, url, *, allow_redirects):
    assert allow_redirects is False
    self.requested.append(url)
    if self.two_requests is not None:
      if len(self.requested) == 2:
        self.two_requests.set()
      await self.two_requests.wait()
    status, body = self.responses[url]

    async def iter_chunked(size):
      for offset in range(0, len(body), size):
        yield body[offset : offset + size]

    yield SimpleNamespace(
      status=status,
      content_length=None,
      content=SimpleNamespace(iter_chunked=iter_chunked),
    )


@pytest.fixture
def peer(monkeypatch):
  async def sync_source_types():
    return None

  async def current_config():
    return SimpleNamespace(http_public_base_url="https://core.example")

  monkeypatch.setattr(SourceManager, "sync_source_types_async", sync_source_types)
  monkeypatch.setattr(PeerManager, "get_current_config_async", current_config)
  published = publish_extension(Extension)
  try:
    yield published.app
  finally:
    published.unpublish()


def _auth(token=None):
  return {"Authorization": f"Bearer {token or create_peer_jwt(settings.jwt_secret)}"}


def test_media_save_writes_one_copy_and_reuses_it_after_reingest(
  async_runner, peer, monkeypatch, semantic_content_assets: Path, sql_reads
):
  photo = (semantic_content_assets / "image.png").read_bytes()
  video = (semantic_content_assets / "video.mp4").read_bytes()
  cdn = CDN()
  cdn.responses.update({PHOTO_URL: (200, photo), VIDEO_URL: (200, video)})
  monkeypatch.setattr(media_storage.aiohttp, "ClientSession", cdn.session)
  photo_id = str(uuid4().int)
  video_id = str(uuid4().int)
  archive = [
    {"id": photo_id, "type": "photo", "url": PHOTO_URL, "alt": "Original caption"},
    {
      "id": video_id,
      "type": "gif",
      "url": PHOTO_URL,
      "video": {
        "variants": [
          {"url": "https://example.org/foreign.mp4", "type": "video/mp4", "bitrate": 99},
          {"url": "https://video.twimg.com/low.mp4", "type": "video/mp4", "bitrate": 1},
          {"url": VIDEO_URL, "type": "video/mp4", "bitrate": 10},
          {"url": "https://video.twimg.com/list.m3u8", "type": "application/x-mpegURL"},
        ]
      },
    },
  ]

  async def exercise():
    result = await write_twitter(TwitterBatch.model_validate({"media": archive}))
    photo_root = result.block_ids["media"][photo_id]
    video_root = result.block_ids["media"][video_id]
    with TestSession() as db:
      pool = StorageModel(type=WRITE_POOL_STORAGE_TYPE.id, config={"storage_ids": [-4]})
      db.add(pool)
      db.commit()
      assert pool.id is not None
    async with graph_uow() as uow:
      legacy = await uow.blocks.create(
        BlockForm(resolver="core.image.v1", storage=-1, content=PHOTO_URL)
      )
      await uow.relations.create(photo_root, _block_id(legacy), "content")

    try:
      async with httpx.AsyncClient(
        base_url="https://core.example", transport=httpx.ASGITransport(app=peer)
      ) as client:
        request = {"media_block_id": photo_root, "target_storage_id": pool.id}
        session_token, _ = _issue_session_token()
        assert (await client.post(SAVE, json=request)).status_code == 401
        forbidden = await client.post(SAVE, json=request, headers=_auth(session_token))
        assert forbidden.status_code == 401
        direct = {"media_block_id": video_root, "target_storage_id": -4}
        denied = await client.post(
          SAVE, json={**request, "target_storage_id": -1}, headers=_auth()
        )
        assert denied.status_code == 409
        assert cdn.requested == []

        cdn.two_requests = asyncio.Event()
        responses = await asyncio.wait_for(
          asyncio.gather(
            *(client.post(SAVE, json=request, headers=_auth()) for _ in range(2))
          ),
          timeout=10,
        )
        assert all(response.status_code == 200 for response in responses), responses
        saved = [response.json() for response in responses]
        assert {value["status"] for value in saved} == {"created", "existing"}
        assert {value["storage_id"] for value in saved} == {-4}
        assert len({value["content_block_id"] for value in saved}) == 1
        photo_child = saved[0]["content_block_id"]

        archive[0]["alt"] = "A later caption"
        await write_twitter(TwitterBatch.model_validate({"media": archive}))
        sql_reads.clear()
        repeat = await client.post(SAVE, json=request, headers=_auth())
        assert 0 < len(sql_reads) <= 4
        assert repeat.json() == {**saved[0], "status": "existing"}

        mp4 = await client.post(SAVE, json=direct, headers=_auth())
        assert mp4.status_code == 200, mp4.text
        assert cdn.requested == [PHOTO_URL, PHOTO_URL, VIDEO_URL]

      async with graph_uow() as uow:
        updated = await uow.blocks.get(photo_root)
        assert updated is not None and "A later caption" in updated.content
        relations = await uow.relations.get(photo_root, include_in=False, content="content")
        assert {relation.to_block_id for relation in relations} == {
          photo_child,
          _block_id(legacy),
        }
        for block_id, resolver, data in (
          (photo_child, "core.image.v1", photo),
          (mp4.json()["content_block_id"], "core.video.v1", video),
        ):
          child = await uow.blocks.get(block_id)
          assert child is not None and child.storage == -4 and child.resolver == resolver
          assert await child.get_hydrated_content() == data
    finally:
      async with graph_uow() as uow:
        storage = await StorageManager.resolve_write_target(-4, uow.storage)
        for block_id in (photo_root, video_root):
          relations = await uow.relations.get(block_id, include_in=False, content="content")
          for relation in relations:
            child = await uow.blocks.get(relation.to_block_id)
            if child is not None and child.storage == -4:
              await storage.delete_content(child.content, uow.storage)
            await uow.blocks.delete(relation.to_block_id)
          await uow.blocks.delete(block_id)
      with TestSession() as db:
        db.delete(pool)
        db.commit()

  async_runner.run(exercise())


def test_media_save_rejects_untrusted_url_redirect_format_and_oversize(
  async_runner, peer, monkeypatch
):
  cdn = CDN()
  monkeypatch.setattr(media_storage.aiohttp, "ClientSession", cdn.session)
  monkeypatch.setattr(media_storage, "DEFAULT_MAX_RESPONSE_BYTES", 64)
  cases = [
    ("https://pbs.twimg.com.example.org/media/host.png", 422),
    ("https://pbs.twimg.com:444/media/port.png", 422),
    ("https://outside.org@pbs.twimg.com/media/userinfo.png", 422),
    ("https://pbs.twimg.com/media/%2e%2e/path.png", 422),
    ("https://pbs.twimg.com/media/redirect.png", 502),
    ("https://pbs.twimg.com/media/incorrect.png", 502),
    ("https://pbs.twimg.com/media/too-large.png", 413),
  ]
  cdn.responses.update(
    {cases[4][0]: (302, b""), cases[5][0]: (200, b"<html>"), cases[6][0]: (200, b"x" * 65)}
  )
  records = [{"id": str(uuid4().int), "type": "photo", "url": url} for url, _ in cases]

  async def exercise():
    result = await write_twitter(TwitterBatch.model_validate({"media": records}))
    roots = result.block_ids["media"]
    try:
      async with httpx.AsyncClient(
        base_url="https://core.example", transport=httpx.ASGITransport(app=peer)
      ) as client:
        for record, (_, status) in zip(records, cases, strict=True):
          response = await client.post(
            SAVE,
            json={"media_block_id": roots[record["id"]], "target_storage_id": -4},
            headers=_auth(),
          )
          assert response.status_code == status, response.text
      assert cdn.requested == list(cdn.responses)
      async with graph_uow() as uow:
        for block_id in roots.values():
          assert not await uow.relations.get(block_id, include_in=False, content="content")
    finally:
      async with graph_uow() as uow:
        for block_id in roots.values():
          await uow.blocks.delete(block_id)

  async_runner.run(exercise())
