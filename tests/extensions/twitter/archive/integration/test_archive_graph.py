"""Native Twitter facts survive sparse, concurrent and cross-source writes."""

from __future__ import annotations

import asyncio
import json
import typing
from types import SimpleNamespace
from unittest import mock

import pytest
import sqlalchemy
import sqlmodel
import twikit
from sqlalchemy import event

from extensions.twitter.api import (
  TwitterAPI,
  TwitterAPIResult,
  _official_archive,
  _twikit_archive,
)
from extensions.twitter.archive_schema import ArchiveBatch, ArchiveQuery
from extensions.twitter.bookmark import CollectConfig, Source
from extensions.twitter.model import TwitterBatch
from extensions.twitter.reconcile import (
  POST_RESOLVER,
  REFERENCE_SCHEMA,
  USER_RESOLVER,
  write_twitter,
)
from extensions.twitter.resolver import TweetResolver
from extensions.twitter.schema import Tweet
from extensions.twitter.x_monkey import (
  decode_submission,
  encode_submission,
  query_archive,
  submit_archive,
)
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.storage import HTTPStorage
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.source import SourceManager
from inkcre_core.persistence.info_base.repository import BlockRepository, RelationRepository
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.storage import StorageBlobModel
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.lexical_retrieval import (
  BlockLexicalRecordModel,
  LexicalMaintenanceOptions,
)
from inkcre_core.schemas.source import SourceModel
from tests.database import TestSession, seed_block, seed_relation

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


def _minimal(post: dict) -> dict:
  return {field: post[field] for field in ("id", "authorId", "createdAt")}


def _record(native_id: str) -> BlockModel:
  with TestSession() as db:
    result = db.exec(
      sqlmodel.select(BlockModel).where(
        BlockModel.resolver == POST_RESOLVER,
        sqlalchemy.cast(BlockModel.content, sqlalchemy.JSON)["id"].as_string() == native_id,
      )
    ).one()
    return result


async def test_native_roundtrip_projection_and_media_are_lazy(full_archive):
  from extensions.twitter import resolver  # noqa: F401

  batch = ArchiveBatch.model_validate(full_archive)
  query = ArchiveQuery(
    **{
      kind: [record.id for record in getattr(batch, kind)]
      for kind in ("users", "posts", "media")
    }
  )
  with mock.patch.object(
    HTTPStorage, "get_raw_content", new_callable=mock.AsyncMock
  ) as fetch:
    fetch.side_effect = AssertionError("metadata read downloaded external media")
    result = await write_twitter(decode_submission(batch))
    assert encode_submission(batch, result).summary.accepted == 2
    assert result.block_ids["users"] == {}
    assert (await query_archive(query)).users[0].status == "missing"
    profile = await write_twitter(decode_submission(ArchiveBatch(users=batch.users)))
    assert profile.changed == {("users", batch.users[0].id)}
    expected = {**result.block_ids, "users": profile.block_ids["users"]}
    expected_ids = {key for group in expected.values() for key in group.values()}
    response = await query_archive(query)
    for kind in ("users", "posts", "media"):
      assert [item.status for item in getattr(response, kind)] == ["found"]
      assert [
        item.data.model_dump(mode="json", exclude_unset=True)
        for item in getattr(response, kind)
      ] == full_archive[kind]
    post = _record(batch.posts[0].id)
    text = await ResolverManager.get(post).get_text(materialize_missing=False)
    assert text and full_archive["posts"][0]["article"]["title"] in text
    byline = f"{batch.users[0].name} @{batch.users[0].handle}"
    assert byline in text
    lexical = await ResolverManager.get(post).get_text(context="lexical")
    assert lexical and byline not in lexical
    assert f"author: {batch.users[0].id}" in lexical
    assert full_archive["posts"][0]["id"] in text
    report = await LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=1000, scan_page_size=50)
    )
    assert not report.diagnostics
    for query_text in (
      batch.posts[0].id,
      batch.users[0].id,
      full_archive["posts"][0]["text"]["text"],
    ):
      matches = (await LexicalRetrievalManager.retrieve_local(query_text)).matches
      assert post.id in {match.block.id for match in matches}
    with TestSession() as db:
      assert set(db.exec(sqlmodel.select(BlockLexicalRecordModel.block))) == expected_ids
      projection = db.get(BlockLexicalRecordModel, post.id)
      assert projection is not None and projection.text == lexical
    renamed = ArchiveBatch.model_validate(
      {"users": [{"id": batch.users[0].id, "name": "Renamed", "handle": "new_handle"}]}
    )
    await submit_archive(renamed)
    replay = await write_twitter(decode_submission(batch))
    assert not replay.changed and replay.block_ids == expected
    updated = await ResolverManager.get(post).get_text()
    assert updated and "Renamed @new_handle" in updated
    assert await ResolverManager.get(post).get_text(context="lexical") == lexical
    assert fetch.await_count == 0
  pure_repost = {
    **_minimal(full_archive["posts"][0]),
    "id": str(int(batch.posts[0].id) + 1000),
    "repostOf": batch.posts[0].id,
  }
  repost = await write_twitter(TwitterBatch.model_validate({"posts": [pure_repost]}))
  repost_response = await query_archive(ArchiveQuery(posts=[pure_repost["id"]]))
  assert repost_response.posts[0].data is not None
  assert (
    repost_response.posts[0].data.model_dump(mode="json", exclude_unset=True) == pure_repost
  )
  assert batch.posts[0].quote is not None
  missing = await query_archive(ArchiveQuery(posts=[batch.posts[0].quote.postId]))
  assert missing.posts[0].status == "missing"
  with TestSession() as db:
    assert db.exec(sqlmodel.select(StorageBlobModel)).first() is None
    assert db.exec(sqlmodel.select(JobModel)).first() is None
    media_id = result.block_ids["media"][batch.media[0].id]
    relations = db.exec(
      sqlmodel.select(RelationModel).where(
        RelationModel.from_block_id == media_id, RelationModel.content == "content"
      )
    ).all()
    assert relations == []
    stored = db.exec(sqlmodel.select(BlockModel)).all()
    assert {row.id for row in stored} == expected_ids | set(
      repost.block_ids["posts"].values()
    )
    assert all(block.storage is None for block in stored)


async def test_sparse_counter_history_and_managed_edges(full_archive):
  await submit_archive(ArchiveBatch.model_validate({"users": full_archive["users"]}))
  result = await write_twitter(TwitterBatch.model_validate(full_archive))
  post = full_archive["posts"][0]
  baseline = _minimal(post)
  updates = [
    (
      {"counts": {"likes": 100}, "countsObservedAt": {"likes": "2026-10-20T01:00:00Z"}},
      100,
      "2026-10-20T01:00:00Z",
      "accepted",
    ),
    (
      {"counts": {"likes": 90}, "countsObservedAt": {"likes": "2026-10-19T01:00:00Z"}},
      100,
      "2026-10-20T01:00:00Z",
      "unchanged",
    ),
    (
      {
        "counts": {"likes": 100},
        "countsObservedAt": {"likes": "2026-10-20T02:00:00.1200Z"},
      },
      100,
      "2026-10-20T02:00:00.1200Z",
      "accepted",
    ),
    ({"counts": {"likes": 101}}, 101, None, "accepted"),
  ]
  for patch, expected, observed, status in updates:
    response = await submit_archive(
      ArchiveBatch.model_validate({"posts": [{**baseline, **patch}]})
    )
    assert response.posts[0].status == status
    stored = json.loads(_record(post["id"]).content)
    assert stored["counts"]["likes"] == expected
    assert stored.get("countsObservedAt", {}).get("likes") == observed
    assert stored["text"] == post["text"]
    assert stored["article"] == post["article"]
    assert _record(post["id"]).id == result.block_ids["posts"][post["id"]]

  root_id = result.block_ids["posts"][post["id"]]
  user_links = [
    seed_relation(root_id, result.block_ids["users"][post["authorId"]], label)
    for label in (
      "my citation",
      json.dumps({"schema": REFERENCE_SCHEMA, "type": ["author"]}),
    )
  ]
  old_media_id = post["mediaIds"][0]
  replacement = str(int(old_media_id) + 1000)
  update = ArchiveBatch.model_validate({"posts": [{**baseline, "mediaIds": [replacement]}]})
  await submit_archive(update)
  with TestSession() as db:
    assert all(db.get(RelationModel, link.id) is not None for link in user_links)
    media_refs = []
    for relation in db.exec(
      sqlmodel.select(RelationModel).where(RelationModel.from_block_id == root_id)
    ).all():
      try:
        grammar = json.loads(relation.content)
      except ValueError:
        continue
      if grammar.get("schema") == REFERENCE_SCHEMA and grammar["type"] == "media":
        target = db.get(BlockModel, relation.to_block_id)
        assert target is not None
        media_refs.append((grammar["position"], json.loads(target.content)["id"]))
    expected = list(
      dict.fromkeys(
        [replacement, post["article"]["coverMediaId"], *post["article"]["mediaIds"]]
      )
    )
    assert sorted(media_refs) == list(enumerate(expected))


async def test_bookmark_joins_legacy_and_native_identity_without_overwriting_text(
  full_archive,
):
  post = full_archive["posts"][0]
  legacy = seed_block(
    TweetResolver.create_block(Tweet(id=int(post["id"]), text="旧加工 [photo]"))
  )
  citation = seed_block(BlockForm(resolver="core.text.v1", content="user citation"))
  assert legacy.id is not None and citation.id is not None
  reference = seed_relation(citation.id, legacy.id, "reference")
  old_attachment = seed_relation(legacy.id, citation.id, "attachment:photo:legacy")
  result = await write_twitter(TwitterBatch.model_validate(full_archive))
  assert result.block_ids["posts"][post["id"]] == legacy.id
  with TestSession() as db:
    persisted_reference = db.get(RelationModel, reference.id)
    assert persisted_reference is not None and persisted_reference.to_block_id == legacy.id
    assert db.get(RelationModel, old_attachment.id) is not None

  source_type = f"{Source.__module__}.{Source.__qualname__}"
  await SourceManager.sync_source_types_async({source_type: Source})
  sparse = {**_minimal(post), "text": {"text": "provider has less detail"}, "lang": "en"}
  provider = mock.Mock()
  provider.get_bookmarks = mock.AsyncMock(
    return_value=TwitterAPIResult(
      batch=TwitterBatch.model_validate({"posts": [sparse]}),
      primary_post_ids=(post["id"],),
      bookmark_user_id=post["authorId"],
    )
  )
  source = await SourceManager.create(source_type, nickname="test Twitter bookmarks")
  assert source.id is not None
  with mock.patch.object(
    TwitterAPI, "new", new_callable=mock.AsyncMock, return_value=provider
  ):
    await Source(source.id).collect(
      JobModel(type="core.source.collect.v1", parameters={}), CollectConfig()
    )
  stored = json.loads(_record(post["id"]).content)
  assert stored["text"] == post["text"]
  assert stored["lang"] == "en"
  with TestSession() as db:
    persisted_source = db.get(SourceModel, source.id)
    assert persisted_source is not None and persisted_source.state is not None
    assert persisted_source.state["latest_tweet_id"] == post["id"]


async def test_real_transaction_lock_preserves_concurrent_supplements_and_rollback(
  full_archive,
):
  baseline = _minimal(full_archive["posts"][0])
  original_lock = BlockRepository.acquire_transaction_lock

  locked, attempted, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

  async def coordinated(repository, namespace):
    task = asyncio.current_task()
    assert task is not None
    if task.get_name() == "second":
      attempted.set()
    await original_lock(repository, namespace)
    if task.get_name() == "first":
      locked.set()
      await release.wait()

  with mock.patch.object(BlockRepository, "acquire_transaction_lock", coordinated):
    first = asyncio.create_task(
      submit_archive(
        ArchiveBatch.model_validate({"posts": [{**baseline, "source": "client"}]})
      ),
      name="first",
    )
    await locked.wait()
    second = asyncio.create_task(
      submit_archive(ArchiveBatch.model_validate({"posts": [{**baseline, "lang": "zh"}]})),
      name="second",
    )
    await attempted.wait()
    release.set()
    await asyncio.gather(first, second)
  async with graph_uow() as uow:
    roots = await uow.blocks.find_json_field_many(
      (POST_RESOLVER, USER_RESOLVER), "id", (baseline["id"], baseline["authorId"])
    )
    posts = [root for root in roots if root.resolver == POST_RESOLVER]
    assert len(posts) == 1
    stored = json.loads(posts[0].content)
    assert stored["source"] == "client" and stored["lang"] == "zh"

  failed: dict[str, typing.Any] = {
    **baseline,
    "id": str(int(baseline["id"]) + 1000),
    "quote": {"postId": str(int(baseline["id"]) + 1001)},
  }
  batch = ArchiveBatch.model_validate({"posts": [failed]})
  with mock.patch.object(
    RelationRepository,
    "create_many",
    new_callable=mock.AsyncMock,
    side_effect=RuntimeError("deterministic persistence failure"),
  ):
    with pytest.raises(RuntimeError, match="deterministic persistence failure"):
      await submit_archive(batch)
  absent = await query_archive(
    ArchiveQuery(posts=[failed["id"], failed["quote"]["postId"]])
  )
  assert [item.status for item in absent.posts] == ["missing", "missing"]
  await submit_archive(batch)
  assert (await query_archive(ArchiveQuery(posts=[failed["id"]]))).posts[
    0
  ].status == "found"


async def test_batch_lookup_tolerates_non_json_and_reports_locatable_corruption(
  full_archive,
):
  batch = ArchiveBatch.model_validate(full_archive)
  await submit_archive(batch)
  unknown = str(int(batch.posts[0].id) + 1000)
  seed_block(BlockForm(resolver="core.text.v1", content="ordinary non-JSON text"))
  seed_block(BlockForm(resolver=POST_RESOLVER, content="broken JSON {"))
  seed_block(
    BlockForm(
      resolver=POST_RESOLVER,
      content=json.dumps({"id": unknown, "authorId": batch.posts[0].authorId}),
    )
  )
  response = await query_archive(ArchiveQuery(posts=[batch.posts[0].id, unknown]))
  assert [item.status for item in response.posts] == ["found", "failed"]


async def test_media_metadata_roundtrips_without_content_blocks(full_archive):
  base = int(full_archive["media"][0]["id"]) + 1000
  records: list[dict[str, typing.Any]] = [
    {"id": str(base), "type": "photo", "url": "https://example.org/image.jpg"},
    {
      "id": str(base + 1),
      "type": "video",
      "url": "https://pbs.twimg.com/poster.jpg",
      "video": {
        "variants": [
          {"url": "https://video.twimg.com/list.m3u8", "type": "application/x-mpegURL"}
        ]
      },
    },
    {"id": str(base + 2), "type": "photo", "url": "https://pbs.twimg.com/\nimage.jpg"},
    {
      "id": str(base + 3),
      "type": "video",
      "url": "https://pbs.twimg.com/poster.jpg",
      "video": {
        "variants": [
          {
            "url": f"https://video.twimg.com/{base}-low.mp4",
            "type": "video/mp4",
            "bitrate": 1,
          },
          {"url": "https://example.org/foreign.mp4", "type": "video/mp4", "bitrate": 99},
          {
            "url": f"https://video.twimg.com/{base}-high.mp4",
            "type": "video/mp4",
            "bitrate": 2,
          },
        ]
      },
    },
  ]
  await write_twitter(TwitterBatch.model_validate({"media": records}))
  response = await query_archive(ArchiveQuery(media=[record["id"] for record in records]))
  assert [item.status for item in response.media] == ["found"] * 4
  for item, expected in zip(response.media, records, strict=True):
    assert item.data and item.data.model_dump(mode="json", exclude_unset=True) == expected
  with TestSession() as db:
    assert db.exec(sqlmodel.select(RelationModel)).first() is None


async def test_representative_batch_keeps_database_round_trips_bounded(full_archive):
  from app.engine import ASYNC_DB_ENGINE

  base = int(full_archive["posts"][0]["id"])
  raw: dict[str, list[dict[str, typing.Any]]] = {"users": [], "posts": [], "media": []}
  for index in range(200):
    user, post, media, quoted = (
      str(base + offset + index) for offset in (0, 1000, 2000, 3000)
    )
    raw["users"].append({"id": user, "handle": f"author{index}", "name": f"Author {index}"})
    raw["posts"].append(
      {
        "id": post,
        "authorId": user,
        "createdAt": "2026-10-19T01:00:00Z",
        "text": {"text": "benchmark " + "正文 " * 40},
        "mediaIds": [media],
        "quote": {"postId": quoted},
      }
    )
    raw["media"].append(
      {
        "id": media,
        "type": "photo",
        "url": f"https://pbs.twimg.com/batch-{base}-{index}.jpg",
      }
    )
  calls: list[str] = []

  def count_round_trip(_connection, _cursor, statement, _parameters, _context, _many):
    calls.append(statement.split(None, 1)[0])

  event.listen(ASYNC_DB_ENGINE.sync_engine, "before_cursor_execute", count_round_trip)
  try:
    result = await submit_archive(ArchiveBatch.model_validate(raw))
  finally:
    event.remove(ASYNC_DB_ENGINE.sync_engine, "before_cursor_execute", count_round_trip)
  assert result.summary.accepted == 400 and result.summary.unchanged == 200
  assert len(calls) < 20, {kind: calls.count(kind) for kind in set(calls)}
  with TestSession() as db:
    blocks = db.exec(sqlmodel.select(BlockModel.resolver)).all()
    assert USER_RESOLVER not in blocks and blocks.count(POST_RESOLVER) == 400
    assert (
      db.exec(
        sqlmodel.select(RelationModel).where(RelationModel.content == "content")
      ).first()
      is None
    )


async def test_official_provider_keeps_source_text_and_exact_id_semantics(full_archive):
  root = full_archive["posts"][0]
  batch = _official_archive(
    [
      {
        "id": root["id"],
        "author_id": root["authorId"],
        "created_at": root["createdAt"],
        "text": "@reply 原始🌏 &amp; https://t.co/media",
        "conversation_id": "1",
        "referenced_tweets": [{"type": "replied_to", "id": "2"}],
      }
    ],
    {},
    "2026-10-19T01:00:00Z",
  )
  assert batch.posts[0].text is not None
  assert batch.posts[0].text.text == "@reply 原始🌏 & https://t.co/media"
  assert batch.posts[0].conversationId == "1"
  assert batch.posts[0].replyTo is not None and batch.posts[0].replyTo.postId == "2"
  result = await write_twitter(batch)
  assert ("posts", root["id"]) in result.changed


async def test_twikit_bookmark_first_then_native_enrichment_keeps_one_root(full_archive):
  post = full_archive["posts"][0]
  media_id = full_archive["media"][0]["id"]
  author = SimpleNamespace(id=post["authorId"], screen_name="source_handle", name="source")
  raw = {
    "rest_id": post["id"],
    "legacy": {
      "created_at": "Sun Oct 18 12:34:56 +0000 2026",
      "full_text": "truncated legacy…",
      "lang": "zh",
      "conversation_id_str": str(int(post["id"]) - 1),
      "in_reply_to_status_id_str": str(int(post["id"]) - 2),
      "entities": {
        "media": [
          {
            "id_str": media_id,
            "type": "photo",
            "media_url_https": full_archive["media"][0]["url"],
            "url": "https://t.co/source",
            "original_info": {"width": 1920, "height": 1080},
          }
        ],
        "urls": [],
      },
    },
    "note_tweet": {
      "note_tweet_results": {
        "result": {
          "text": "@mention 完整🌏 &amp; https://t.co/source",
        }
      }
    },
  }
  tweet = twikit.Tweet(mock.Mock(), raw, typing.cast(twikit.User, author))
  batch = _twikit_archive((tweet,), "2026-10-19T01:00:00Z")
  assert batch.users == []
  assert batch.posts[0].authorId == author.id
  assert batch.posts[0].replyTo is not None and batch.posts[0].text is not None
  assert batch.posts[0].conversationId != batch.posts[0].replyTo.postId
  assert batch.posts[0].text.text == "@mention 完整🌏 & https://t.co/source"
  assert [media.id for media in batch.media] == [media_id]
  source_type = f"{Source.__module__}.{Source.__qualname__}"
  await SourceManager.sync_source_types_async({source_type: Source})
  source = await SourceManager.create(source_type, nickname="Twikit first")
  assert source.id is not None
  provider = mock.Mock()
  provider.get_bookmarks = mock.AsyncMock(
    return_value=TwitterAPIResult(
      batch=batch, primary_post_ids=(post["id"],), bookmark_user_id=author.id
    )
  )
  with (
    mock.patch.object(
      TwitterAPI, "new", new_callable=mock.AsyncMock, return_value=provider
    ),
    mock.patch.object(
      HTTPStorage,
      "get_raw_content",
      new_callable=mock.AsyncMock,
      side_effect=AssertionError("Bookmark indexing downloaded external media"),
    ) as fetch,
  ):
    await Source(source.id).collect(
      JobModel(type="core.source.collect.v1", parameters={}), CollectConfig()
    )
    root = _record(post["id"])
    report = await LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=1000, scan_page_size=50)
    )
    assert all(entry.block != root.id for entry in report.diagnostics), report.diagnostics
    matches = (await LexicalRetrievalManager.retrieve_local(post["id"])).matches
    assert root.id in {match.block.id for match in matches}
    assert fetch.await_count == 0
  enriched = await write_twitter(TwitterBatch.model_validate(full_archive))
  assert enriched.block_ids["posts"][post["id"]] == root.id
  assert json.loads(_record(post["id"]).content)["text"] == post["text"]
