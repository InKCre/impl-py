"""Use real PostgreSQL, graph triggers, media decoding, metering and ranking."""

import base64
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
import sqlalchemy

from inkcre_core.auth import create_peer_jwt
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.resolver.image import ImageResolver
from inkcre_core.business.info_base.resolver.video import VideoResolver
from inkcre_core.business.media_retrieval.search import coverage
from inkcre_core.business.feature_retrieval import retrieve_features
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.persistence.semantic_retrieval.media import media_uow
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  EmbeddingCapability,
  EmbeddingProfileModel,
)
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.media_retrieval import MediaReference
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.semantic_retrieval import EmbeddingMaintenanceOptions
from tests.database import TestSession
from tests.info_base.resolver.test_video_media import _make_video
from tests.media_retrieval.test_media import drawing

pytestmark = pytest.mark.database


@pytest.fixture
def graph(monkeypatch, async_runner):
  register_core_resolvers()
  with TestSession() as db:
    provider = AIProviderModel(
      name="media-test",
      dialect="core.dashscope-multimodal.v1",
      config={"api_key": "unused", "monthly_budget_cny": "2"},
    )
    db.add(provider)
    db.flush()
    model = AIModelModel(
      provider=provider.id,
      native_model_id="qwen3-vl-embedding",
      capabilities=(
        EmbeddingCapability(
          input_modalities=("text", "image"), output_modalities=("vector",)
        ),
      ),
    )
    db.add(model)
    db.flush()
    profile = EmbeddingProfileModel(ai_model=model.id, dimensions=256, media=True)
    db.add(profile)
    items = [
      BlockModel(resolver="core." + kind + ".v1", content=value)
      for kind, value in (
        ("image", "one"),
        ("image", "copy"),
        ("video", "clip"),
        ("text", "parent"),
        ("text", "[01:23] 海边日落"),
      )
    ]
    db.add_all(items)
    db.flush()
    ids = [b.id for b in items]
    db.add_all(
      [
        RelationModel(from_=ids[3], to_=ids[0], content='{"type":"media","position":0}'),
        RelationModel(from_=ids[2], to_=ids[4], content="subtitle"),
      ]
    )
    pid, aid = profile.id, provider.id
    db.commit()

  async def image(self):
    return "image", drawing()

  async def video(self):
    return "video", _make_video(colors=(16, 16, 224, 224), audio=True)

  async def prepare_queue():
    from inkcre_core.business.media_retrieval.maintenance import kinds

    async with media_uow() as repo:
      await repo.discover(kinds())

  # Equal due times intentionally have a UUID tie-breaker. Control dispatch order
  # for the fake provider and for the first-call budget pause.
  async_runner.run(prepare_queue())
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("""
      UPDATE inkcre_internal.semantic_index_targets
      SET due_at=statement_timestamp()-(CAST(:last AS int)-block)*interval '1 second'
      WHERE profile=:pid
    """),
      {"last": ids[2], "pid": pid},
    )
    db.commit()

  monkeypatch.setattr(ImageResolver, "read_media", image)
  monkeypatch.setattr(VideoResolver, "read_media", video)
  try:
    yield pid, aid, ids
  finally:
    with TestSession() as db:
      for sql in (
        "DELETE FROM inkcre.blocks WHERE id=ANY(:ids)",
        "DELETE FROM inkcre.embedding_profiles WHERE id=:pid",
        "DELETE FROM inkcre.ai_models WHERE provider=:aid",
        "DELETE FROM inkcre.ai_providers WHERE id=:aid",
      ):
        db.connection().execute(sqlalchemy.text(sql), {"ids": ids, "pid": pid, "aid": aid})
      db.commit()


def test_rejection_is_per_frame_and_does_not_stop_ranking(graph, async_runner, monkeypatch):
  pid, aid, ids = graph
  calls = []
  run = async_runner.run

  async def dispatch(self, url, *, headers, json):
    parts = json["input"]["contents"]
    calls.append(parts)
    if len(calls) == 2:
      return httpx.Response(400, json={"code": "DataInspectionFailed"})
    return httpx.Response(
      200,
      json={
        "output": {"embeddings": [{"index": 0, "embedding": [1.0] * 256}]},
        "usage": {"input_tokens": 22, "image_tokens": 64 if "image" in parts[-1] else 0},
      },
    )

  monkeypatch.setattr(httpx.AsyncClient, "post", dispatch)
  run(LexicalRetrievalManager.rebuild())
  assert run(SemanticRetrievalManager.can_maintain(pid))
  for _ in range(4):
    run(
      SemanticRetrievalManager.maintain(pid, EmbeddingMaintenanceOptions(max_embeddings=1))
    )
  status = run(coverage(pid))
  assert status.targets == {"ready": 2, "rejected": 1}
  assert status.duplicates == 1
  detail = run(coverage(pid, ids[2]))
  assert [
    (item.at_ms, item.state) for item in detail.positions if item.kind == "frame"
  ] == [(0, "rejected"), (2000, "ready")]
  assert len(calls) == 3
  result = run(
    retrieve_features(
      FeatureQuery(
        reference=MediaReference(block=ids[0]),
        profile=pid,
        features=("exact", "duplicate", "shape", "semantic"),
      )
    )
  )
  assert result.items[0].entity == f"block:{ids[1]}"
  assert {e.feature for e in result.items[0].reasons} == {
    "exact",
    "duplicate",
    "shape",
    "semantic",
  }
  frame = run(
    retrieve_features(
      FeatureQuery(
        reference=MediaReference(block=ids[2], at_ms=0), profile=pid, features=("semantic",)
      )
    )
  )
  assert frame.status == "failed" and frame.errors[0].code == "rejected" and len(calls) == 3
  found = run(
    retrieve_features(
      FeatureQuery(query="海边", profile=pid, features=("semantic", "words"))
    )
  )
  clip = next(m for m in found.items if m.entity == f"block:{ids[2]}")
  assert {e.feature: e.evidence.at_ms for e in clip.reasons} == {
    "semantic": 2000,
    "words": 83000,
  }
  image = next(m for m in found.items if m.entity == f"block:{ids[0]}")
  assert "sources" not in image.reasons[0].evidence.model_dump()
  assert image.reasons[0].evidence.copies == ids[:2]
  with TestSession() as db:
    rows = (
      db.connection()
      .execute(
        sqlalchemy.text("""
      SELECT currency,visual_tokens,settled_nano,settled_nusd,released_at IS NOT NULL
      FROM inkcre_internal.ai_cost_reservations WHERE provider=:aid ORDER BY created_at
    """),
        {"aid": aid},
      )
      .all()
    )
    assert rows[0] == ("CNY", 64, 130600, None, False)
    assert rows[1] == ("CNY", None, None, None, True)
    assert rows[-1] == ("CNY", 0, 15400, None, False)
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.blocks SET content='new' WHERE id=:id"), {"id": ids[0]}
    )
    db.commit()
  assert run(coverage(pid)).targets == {"ready": 1, "rejected": 1}
  run(SemanticRetrievalManager.maintain(pid))
  assert run(coverage(pid)).duplicates == 1 and len(calls) == 4


def test_media_follows_local_capability_across_claim_and_rebuild(
  graph, async_runner, monkeypatch
):
  from contextlib import nullcontext
  from unittest.mock import AsyncMock

  from inkcre_core.business.ai.main import AIManager
  from inkcre_core.business.info_base.resolver import (
    ResolverManager,
    UnsupportedResolverCapability,
  )
  from inkcre_core.business.media_retrieval.maintenance import kinds
  from inkcre_core.context import current_core
  from inkcre_core.persistence.semantic_retrieval.media import MediaRepository

  pid, _, ids = graph
  run = async_runner.run

  async def unexpected(self):
    pytest.fail("Disabled reader was called")

  monkeypatch.setattr(AIManager, "embed_media", AsyncMock(return_value=(1.0,) * 256))

  # One Peer loses the reader after reserving the first item.
  core = current_core()
  claim = MediaRepository.claim

  async def available_here():
    async with media_uow() as repo:
      return await repo.pending(media_resolvers=list(kinds()))

  with monkeypatch.context() as stopped:

    async def stop_after_claim(*args, **kwargs):
      batch = await claim(*args, **kwargs)
      stopped.setattr(core, "admit", lambda c: nullcontext(c is not ImageResolver))
      return batch

    stopped.setattr(ImageResolver, "read_media", unexpected)
    stopped.setattr(MediaRepository, "claim", stop_after_claim)
    run(SemanticRetrievalManager.maintain(pid))
    assert run(coverage(pid)).targets == {"ready": 1, "pending": 2}
    assert pid not in run(available_here())
    block = BlockModel(id=ids[0], resolver="core.image.v1", content="one")
    with pytest.raises(UnsupportedResolverCapability):
      run(ResolverManager.invoke_method(block, "read_media", {}))
  assert pid in run(available_here())
  run(SemanticRetrievalManager.maintain(pid))
  assert run(coverage(pid)).duplicates == 1

  # A third Peer without the reader must not erase previously paid evidence.
  monkeypatch.delitem(ResolverManager.RESOLVER_CLS, "core.image.v1")
  run(SemanticRetrievalManager.rebuild(pid))
  assert run(coverage(pid)).duplicates == 1


def test_http_and_late_completion(graph, async_runner, monkeypatch):
  from run import api_app, settings

  pid, aid, ids = graph

  async def stale():
    from inkcre_core.business.media_retrieval.maintenance import kinds

    async with media_uow() as repo:
      await repo.discover(kinds())
      (first,) = await repo.claim(pid, 1)
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("UPDATE inkcre.blocks SET content='new' WHERE id=:id"),
        {"id": first.block},
      )
      db.commit()
    async with media_uow() as repo:
      assert not await repo.save(first, [], None, None)

  async_runner.run(stale())
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  client = TestClient(
    api_app, headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  )
  response = client.get("/retrieval/media/status", params={"profile": pid})
  assert response.status_code == 200 and response.json()["targets"] == {"pending": 2}
  payload = {
    "profile": pid,
    "reference": {"image_base64": base64.b64encode(drawing()).decode()},
    "features": ["shape"],
  }
  response = client.post("/retrieval/features", json=payload)
  assert response.status_code == 200 and response.json()["items"] == []
  assert (
    client.post(
      "/retrieval/features",
      json={**payload, "reference": {**payload["reference"], "block": ids[0]}},
    ).status_code
    == 422
  )


def test_budget_pause_archived_reference_and_graph_changes(
  graph, async_runner, monkeypatch
):
  from extensions.twitter.reconcile import MEDIA_RESOLVER
  from extensions.twitter.resolver import ArchiveMediaResolver
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.business.media_retrieval.maintenance import kinds

  pid, aid, ids = graph
  run = async_runner.run
  monkeypatch.setitem(ResolverManager.RESOLVER_CLS, MEDIA_RESOLVER, ArchiveMediaResolver)

  async def unexpected(*args, **kwargs):
    pytest.fail("No AI requests with zero monthly budget")

  monkeypatch.setattr(httpx.AsyncClient, "post", unexpected)
  with TestSession() as db:
    parent = BlockModel(resolver=MEDIA_RESOLVER, content='{"id":"890"}')
    db.add(parent)
    db.flush()
    ids.append(parent.id)
    relation = RelationModel(from_=parent.id, to_=ids[0], content="content")
    db.add(relation)
    db.flush()
    rid = relation.id
    db.connection().execute(
      sqlalchemy.text("""
      UPDATE inkcre.ai_providers SET config=jsonb_set(config,'{monthly_budget_cny}','"0"')
      WHERE id=:aid
    """),
      {"aid": aid},
    )
    db.commit()

  async def discover():
    async with media_uow() as repo:
      await repo.discover(kinds())
      return await repo.pending()

  assert pid in run(discover())
  assert run(coverage(pid)).targets == {"pending": 3}
  assert run(coverage(pid, ids[-1])).block == ids[0]
  run(SemanticRetrievalManager.maintain(pid))
  assert pid not in run(discover())
  assert run(coverage(pid)).targets == {"budget": 1, "pending": 2}
  result = run(
    retrieve_features(
      FeatureQuery(
        reference=MediaReference(image_base64=base64.b64encode(drawing()).decode()),
        features=("exact", "shape", "semantic"),
        profile=pid,
      )
    )
  )
  assert result.errors[0].code == "budget"
  assert result.items[0].entity == f"block:{ids[0]}"
  assert "exact" in {e.feature for e in result.items[0].reasons}
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("DELETE FROM inkcre.relations WHERE id=:id"), {"id": rid}
    )
    db.commit()
  run(discover())
  assert run(coverage(pid, ids[-1])).targets == {"pending": 1}
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.embedding_profiles SET media=false WHERE id=:id"),
      {"id": pid},
    )
    assert (
      not db.connection()
      .execute(
        sqlalchemy.text("""
      SELECT FROM inkcre_internal.semantic_index_targets WHERE profile=:id
    """),
        {"id": pid},
      )
      .all()
    )
    db.commit()


def test_cross_modal_features_are_composable_over_http_and_mcp(
  graph,
  async_runner,
  monkeypatch,
):
  from mcp.client import Client
  from app.business.sink.mcp import MCPSink
  from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
  from inkcre_core.schemas.sink import SinkModel
  import run as web

  pid, _, ids = graph
  calls = []

  async def dispatch(self, url, *, headers, json):
    calls.append(json["input"]["contents"])
    return httpx.Response(
      200,
      json={
        "output": {"embeddings": [{"index": 0, "embedding": [1.0] * 256}]},
        "usage": {
          "input_tokens": 22,
          "image_tokens": 64 if "image" in calls[-1][-1] else 0,
        },
      },
    )

  monkeypatch.setattr(httpx.AsyncClient, "post", dispatch)
  monkeypatch.setattr(web, "RUNTIME_STATUS", SimpleNamespace(ready=True))
  with TestSession() as db, db.begin():
    db.add(RelationModel(from_=ids[3], to_=ids[2], content="media"))
    subtitle = db.get(BlockModel, ids[4])
    assert subtitle is not None
    subtitle.content += "\n[02:15] 海边潮声"
  async_runner.run(SemanticRetrievalManager.maintain(pid))
  async_runner.run(LexicalRetrievalManager.rebuild())
  payload = {
    "profile": pid,
    "query": "海边",
    "reference": {"block": ids[0]},
    "features": ["semantic", "words"],
    "matches_limit": 1,
    "limit": 1,
  }
  video = f"block:{ids[2]}"
  parent = f"block:{ids[3]}"
  client = TestClient(
    web.api_app,
    headers={"Authorization": f"Bearer {create_peer_jwt(web.settings.jwt_secret)}"},
  )

  def post(body, path="/retrieval/features"):
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text[:500]
    return response.json()

  first = post(payload)
  assert first["status"] == "found"
  clip = first["items"][0]
  assert clip["entity"] == video
  assert [r["feature"] for r in clip["reasons"]] == ["semantic", "words"]
  assert all(r["matches_total"] == 2 and r["matches_shown"] == 1 for r in clip["reasons"])
  assert clip["reasons"][1]["evidence"]["at_ms"] == 83000
  assert all("sources" not in r["evidence"] for r in clip["reasons"])
  assert {"image", "text"} == {k for part in calls[-1] for k in part}
  second = post({**payload, "cursor": first["next_cursor"]})
  assert [row["entity"] for row in second["items"]] == [f"block:{ids[1]}"]
  assert not second.get("next_cursor")
  count = len(calls)
  for change in (
    {"query": "changed"},
    {"reference": {"block": ids[1]}},
    {"features": ["words", "semantic"]},
  ):
    assert (
      client.post(
        "/retrieval/features", json={**payload, **change, "cursor": first["next_cursor"]}
      ).status_code
      == 422
    )
  assert len(calls) == count
  grouped = post({"profile": pid, "query": "海边", "features": ["words", "lexical"]})
  assert {row["entity"] for row in grouped["items"]} >= {video, f"block:{ids[4]}"}
  assert len(calls) == count
  filtered = post({**payload, "filters": {"resolver": {"eq": "core.image.v1"}}})
  assert filtered["items"][0]["entity"] == f"block:{ids[1]}"
  assert not filtered.get("next_cursor")
  visual = post(
    {
      "features": ["semantic"],
      "reference": {"block": ids[0]},
      "profile": pid,
      "filters": {"resolver": {"eq": "core.video.v1"}},
      "min_score": 0.9,
    }
  )
  top = visual["items"][0]
  assert top["entity"] == video
  assert top["reasons"][0]["evidence"]["kind"] == "frame"
  assert top["reasons"][0]["score"] >= 0.9
  text = {"query": "海边", "features": ["semantic"], "profile": pid, "limit": 1}
  assert post({**text, "target": "media"})["items"]
  inferred = post(text)
  assert inferred["items"][0]["reasons"][0]["profile"] == pid
  assert inferred["next_cursor"]
  count = len(calls)
  changed_threshold = client.post(
    "/retrieval/features",
    json={**text, "min_score": 0.9, "cursor": inferred["next_cursor"]},
  )
  assert changed_threshold.status_code == 422 and len(calls) == count
  partial = post({**payload, "reference": {"image_base64": "invalid"}})
  assert partial["items"][0]["entity"] == video
  assert partial["errors"][0]["feature"] == "semantic"
  assert partial["errors"][0]["code"] == "unavailable"
  assert len(calls) == count

  async def scenario():
    sink = MCPSink(SinkModel(id=1, type="core.mcp.v1", config={"pat": "test-only"}))
    async with Client(sink._create_server(), mode="legacy") as mcp:

      async def call(name, args):
        result = await mcp.call_tool(name, args)
        assert not result.is_error and result.structured_content is not None, result
        return result.structured_content

      mcp_page = await call("query", payload)
      assert mcp_page["results"] == [clip]
      assert mcp_page["next_cursor"] == first["next_cursor"]
      script = (
        f'found = fetch(features(["semantic", "words"], query="海边", block={ids[0]}, '
        f"profile={pid}, limit=1, matches_limit=1))\n"
        'hits(found) | hits(found).expand(direction="in")'
      )
      answer = await call("run_retrieval_program", {"script": script})
      rows = {item["entity"]: item for item in answer["items"]}
      assert rows[video]["reasons"][1]["evidence"]["at_ms"] == 83000
      assert rows[parent]["reasons"][0]["from"] == video
      restored = await call(
        "run_retrieval_program", {"session": answer["session"], "script": "found"}
      )
      assert restored["items"][0]["entity"] == video

  async_runner.run(scenario())

  # Binding writes affect words immediately, without re-embedding the video.
  before = len(calls)
  words = {"profile": pid, "features": ["words"], "query": "海边"}
  assert post(words)["items"][0]["entity"] == video
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlalchemy.text(
        "UPDATE inkcre.relations SET content='reference' WHERE from_=:v AND to_=:s"
      ),
      {"v": ids[2], "s": ids[4]},
    )
  assert not post(words)["items"]
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlalchemy.text(
        "UPDATE inkcre.relations SET content='subtitle:zh' WHERE from_=:v AND to_=:s"
      ),
      {"v": ids[2], "s": ids[4]},
    )
  assert post(words)["items"][0]["entity"] == video
  with TestSession() as db, db.begin():
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.blocks SET content='[02:00] 雪山' WHERE id=:i"),
      {"i": ids[4]},
    )
  assert not post(words)["items"]
  async_runner.run(LexicalRetrievalManager.maintain())
  assert (
    post({**words, "query": "雪山"})["items"][0]["reasons"][0]["evidence"]["at_ms"]
    == 120000
  )
  assert len(calls) == before


def test_source_http_backoff_tracks_current_pointer_and_status(
  graph, async_runner, monkeypatch
):
  import aiohttp
  from typing import cast

  pid, _, ids = graph
  block = ids[0]
  status = 404

  async def missing(self):
    raise aiohttp.ClientResponseError(
      cast(aiohttp.RequestInfo, None), (), status=status, message="signed-url-hidden"
    )

  # A broken event recorder must not change the reason or the next retry.
  reported = []

  def broken(name, attributes):
    if name == "source.read_failed":
      reported.append(attributes)
      raise RuntimeError("event backend is down")

  monkeypatch.setattr("inkcre_core.libs.obsrv.telemetry.record_event", broken)
  monkeypatch.setattr(ImageResolver, "read_media", missing)
  for status, reason, hours in (
    (404, "http_404", 1),
    (404, "http_404", 24),
    (403, "http_403", 1),
    (403, "http_403", 24),
    (401, "http_401", 1),
    (429, "http_429", 1),
    (503, "http_503", 1),
    (410, "http_410", 1),
    (410, "http_410", 24),
  ):
    with TestSession() as db:
      db.connection().execute(
        sqlalchemy.text("""
        UPDATE inkcre_internal.semantic_index_targets
        SET due_at=now()-interval '1 day' WHERE profile=:pid AND block=:b
      """),
        {"pid": pid, "b": block},
      )
      db.commit()
    result = async_runner.run(
      SemanticRetrievalManager.maintain(pid, EmbeddingMaintenanceOptions(scan_page_size=1))
    )
    assert result.failed == 1
    (event,) = reported
    reported.clear()
    assert result.diagnostics[0].reason == reason == event["reason"]
    assert "signed-url-hidden" not in result.model_dump_json() + str(event)
    with TestSession() as db:
      remaining = db.connection().scalar(
        sqlalchemy.text("""
        SELECT extract(epoch FROM due_at-now()) FROM inkcre_internal.semantic_index_targets
        WHERE profile=:pid AND block=:b
      """),
        {"pid": pid, "b": block},
      )
      assert hours * 3600 - 30 < remaining <= hours * 3600
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text("UPDATE inkcre.blocks SET content='new' WHERE id=:b"), {"b": block}
    )
    db.commit()
  assert async_runner.run(coverage(pid, block)).targets == {"not_indexed": 1}


def test_failure_details_do_not_require_known_ids_or_a_second_read(
  graph, async_runner, monkeypatch, caplog
):
  from run import api_app, settings

  pid, _, ids = graph
  calls = []

  async def timeout(self):
    calls.append(1)
    raise TimeoutError("private-signed-pointer")

  monkeypatch.setattr(ImageResolver, "read_media", timeout)
  report = async_runner.run(
    SemanticRetrievalManager.maintain(
      pid, EmbeddingMaintenanceOptions(scan_page_size=2, diagnostic_limit=1)
    )
  )
  assert report.failed == 2 and report.diagnostics[0].reason == "source_timeout"
  assert "private-signed-pointer" not in caplog.text
  monkeypatch.setattr("run.RUNTIME_STATUS", SimpleNamespace(ready=True))
  client = TestClient(
    api_app, headers={"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  )
  params = {"profile": pid, "reason": "source_timeout", "limit": 1}
  path = "/retrieval/media/status"
  page = client.get(path, params=params).json()
  assert page["targets"]["source_timeout"] == 2
  assert page["matching"][0]["block"] == page["next_after_block"] == ids[0]
  assert page["matching"][0]["retry_at"]
  last = client.get(path, params={**params, "after_block": ids[0]}).json()
  assert [item["block"] for item in last["matching"]] == [ids[1]]
  assert not last.get("next_after_block")
  assert len(calls) == 2
  assert client.get(path, params={"after_block": ids[0]}).status_code == 422
  assert client.get(path, params={**params, "block": ids[0]}).status_code == 422
  for features in (["shape"], ["words", "shape"]):
    response = client.post(
      "/retrieval/features",
      json={
        "profile": pid,
        "reference": {"block": ids[0]},
        "features": features,
        **({"query": "sea"} if "words" in features else {}),
      },
    )
    assert response.status_code == 200
    assert "source_timeout" in response.json()["errors"][0]["message"]
    assert "private-signed-pointer" not in response.text
