import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
import json
import os
import subprocess
import sys

import fastapi
import httpx
from mcp.client import Client
import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlmodel import Session, col

from app.business.sink.mcp import MCPSink
from app.routes.retrieval import ROUTER
from inkcre_core.auth import create_peer_jwt
from inkcre_core.business.ai import AIManager
from inkcre_core.business.feature_retrieval import retrieve_features
from inkcre_core.business.graph_retrieval import (
  GraphNavigationRetrievalManager,
  SemanticPropagation,
  expand,
  propagate,
)
from inkcre_core.business.info_base.resolver import (
  ResolverManager,
  TextResolver,
  register_core_resolvers,
)
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval.main import (
  SEMANTIC_RETRIEVAL_CONFIG_KEY,
  SEMANTIC_RETRIEVAL_CONFIG_SCHEMA,
  SemanticRetrievalManager,
)
from inkcre_core.persistence.retrieval_program.repository import SessionRepository
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  AssistantMessage,
  BlockEmbeddingModel,
  EmbeddingCapability,
  EmbeddingProfileModel,
  ToolCall,
)
from inkcre_core.schemas.deployment_config import DeploymentConfigModel
from inkcre_core.schemas.feature_retrieval import FeatureQuery
from inkcre_core.schemas.graph_retrieval import ExpansionOptions, PropagationOptions
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
from inkcre_core.schemas.retrieval_program import ProgramError
from inkcre_core.schemas.retrieval_session import RetrievalSession
from inkcre_core.schemas.sink import SinkModel
from tests.database import TestSession, seed_blocks, seed_relation

pytestmark = pytest.mark.database
SAMPLES = Path(__file__).parent / "samples"


@pytest.fixture
def graph_fixture(async_runner, monkeypatch):
  register_core_resolvers()
  monkeypatch.setitem(ResolverManager.RESOLVER_CLS, "pdf", TextResolver)
  monkeypatch.setitem(ResolverManager.RESOLVER_CLS, "memos", TextResolver)
  with TestSession() as db, db.begin():
    seed, target, memo = seed_blocks(
      [
        BlockForm(resolver="pdf", content="迁移 回滚 步骤 发布事故复盘"),
        BlockForm(resolver="pdf", content="决定 PostgreSQL 升级采用滚动发布"),
        BlockForm(resolver="memos", content="回滚 预案"),
      ],
      db,
    )
    assert seed.id and target.id and memo.id
    source, dest, note = seed.id, target.id, memo.id
    cites = seed_relation(source, dest, "cites", db)
    seed_relation(source, dest, "supersedes", db)
    seed_relation(dest, note, "derived_from", db)
  try:
    async_runner.run(LexicalRetrievalManager.rebuild())
    yield source, dest, note, cites.id
  finally:
    with TestSession() as db, db.begin():
      db.connection().execute(
        delete(BlockModel).where(col(BlockModel.id).in_([source, dest, note]))
      )


def test_paths_count_parallel_walks_before_paging_and_enforce_budget(
  async_runner, graph_fixture
):
  from inkcre_core.business.retrieval_program.host import RetrievalHost

  source, dest, note, cites = graph_fixture
  with TestSession() as db, db.begin():
    seed_relation(source, dest, "cites", db)
    seed_relation(dest, note, "derived_from", db)
    seed_relation(dest, source, "derived_from", db)

  async def query(budget, offset):
    host = RetrievalHost()
    host.remaining_edges = budget
    total, rows = await host.paths(
      f"block:{source}", [("out", "cites"), ("both", "derived_from")], 1, offset
    )
    assert host.remaining_edges == 0
    assert total == 2
    return rows[0]

  count, steps = async_runner.run(query(5, 0))
  assert count == "4"
  assert steps[0] == (f"relation:{cites}", "out", "cites", f"block:{dest}")
  assert steps[1][1:] == ("out", "derived_from", f"block:{note}")
  count, steps = async_runner.run(query(5, 1))
  assert count == "2"
  assert steps[1][1:] == ("out", "derived_from", f"block:{source}")
  with pytest.raises(ProgramError) as error:
    async_runner.run(query(4, 0))
  assert error.value.diagnostic.limit == "graph_edges"


def test_paths_distinguish_absent_edges_from_deleted_start(async_runner, graph_fixture):
  from inkcre_core.business.retrieval_program.host import RetrievalHost
  from inkcre_core.schemas.graph_navigation_retrieval import GraphDirection

  source, *_ = graph_fixture

  async def no_match():
    host = RetrievalHost()
    steps: list[tuple[GraphDirection, str]] = [("out", "absent")]
    assert await host.paths(f"block:{source}", steps, 1, 0) == (0, [])
    with TestSession() as db, db.begin():
      db.connection().execute(delete(BlockModel).where(col(BlockModel.id) == source))
    with pytest.raises(ValueError, match="Start block"):
      await host.paths(f"block:{source}", steps, 1, 0)

  async_runner.run(no_match())


@pytest.fixture
def models(monkeypatch, graph_fixture):
  source, _, _, _ = graph_fixture
  with TestSession() as db, db.begin():
    provider = AIProviderModel(
      name="Monty samples",
      dialect="core.openai-compatible.v1",
      config={"api_key": "unused"},
    )
    db.add(provider)
    db.flush()
    model = AIModelModel(
      provider=provider.id,
      native_model_id="monty-samples",
      capabilities=(
        EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
      ),
    )
    db.add(model)
    db.flush()
    profile = EmbeddingProfileModel(name="Monty samples", ai_model=model.id, dimensions=3)
    db.add(profile)
    db.flush()
    db.add(
      BlockEmbeddingModel(
        profile=profile.id,
        block=source,
        embedding=[1.0, 0.0, 0.0],
      )
    )
    provider_id, model_id, profile_id = provider.id, model.id, profile.id
    config = db.get(DeploymentConfigModel, SEMANTIC_RETRIEVAL_CONFIG_KEY)
    previous = (config.schema_id, config.value) if config else None
    if config is None:
      config = DeploymentConfigModel(key=SEMANTIC_RETRIEVAL_CONFIG_KEY)
      db.add(config)
    config.schema_id = SEMANTIC_RETRIEVAL_CONFIG_SCHEMA
    config.value = {"default_profile": profile_id}

  async def embed(_cls, model, inputs, dimensions, *, purpose="document", records=None):
    assert model == model_id and dimensions == 3
    return tuple((1.0, 0.0, 0.0) for _ in inputs)

  async def chat(model, messages, tools, tool_choice):
    prompt = json.loads(messages[1].content[0].text)
    return AssistantMessage(
      tool_calls=(
        ToolCall(
          id="test-decision",
          tool=tool_choice.tool,
          arguments={"choices": ["是"] * len(prompt["candidates"])},
        ),
      )
    )

  monkeypatch.setattr(AIManager, "embed", classmethod(embed))
  monkeypatch.setattr(AIManager, "chat", chat)
  try:
    yield model_id
  finally:
    with TestSession() as db, db.begin():
      config = db.get(DeploymentConfigModel, SEMANTIC_RETRIEVAL_CONFIG_KEY)
      assert config is not None
      if previous is None:
        db.delete(config)
      else:
        config.schema_id, config.value = previous
      db.connection().execute(
        delete(BlockEmbeddingModel).where(col(BlockEmbeddingModel.profile) == profile_id)
      )
      db.connection().execute(
        delete(EmbeddingProfileModel).where(col(EmbeddingProfileModel.id) == profile_id)
      )
      db.connection().execute(delete(AIModelModel).where(col(AIModelModel.id) == model_id))
      db.connection().execute(
        delete(AIProviderModel).where(col(AIProviderModel.id) == provider_id)
      )


def test_scripts_and_restore_via_http(async_runner, graph_fixture, models, monkeypatch):
  from app.engine import ASYNC_DB_ENGINE
  from inkcre_core.business.retrieval_program import close_retrieval_pool

  async def decision_model():
    pool = ASYNC_DB_ENGINE.pool
    assert isinstance(pool, AsyncAdaptedQueuePool) and pool.checkedout() == 0
    return models

  limits = []
  retrieve_vector = SemanticRetrievalManager.retrieve_vector

  async def record_candidates(profile, vector, options, window):
    limits.append(options.limit)
    return await retrieve_vector(profile, vector, options, window)

  monkeypatch.setattr(SemanticRetrievalManager, "retrieve_vector", record_candidates)

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.host.configured_decision_model", decision_model
  )
  source, dest, memo, cites = graph_fixture
  app = fastapi.FastAPI()
  app.include_router(ROUTER)
  owner_engine = create_engine(os.environ["MIGRATION_DATABASE_URL"])

  async def run():
    sessions = set()
    try:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
      ) as client:

        async def turn(number, index=1, **kwargs):
          script = (SAMPLES / f"{number}-{index}.monty").read_text()
          response = await client.post(
            "/retrieval/programs", json={"script": script, **kwargs}
          )
          assert response.status_code == 200, (number, response.text)
          result = response.json()
          assert result["diagnostics"] == []
          sessions.add(UUID(result["session"]))
          return result

        one = await turn(1)
        assert {item["entity"] for item in one["items"]} >= {
          f"block:{source}",
          f"block:{dest}",
        }
        two = await turn(2)
        assert two["items"][0]["entity"] == f"block:{dest}"
        assert two["items"][0]["reasons"][0]["kind"] == "propagation"
        three = await turn(3)
        assert three["items"][0]["reasons"] == [{"kind": "script", "summary": "决策链加权"}]
        assert three["items"][0]["entity"] == f"block:{dest}"
        four = await turn(4)
        assert f"block:{source}" in {item["entity"] for item in four["items"]}
        five = await turn(5)
        assert five["items"][0]["entity"] == f"block:{memo}"
        first = await turn(6)
        assert first["items"] is None and first["value"][0][1] == "pdf"
        await close_retrieval_pool()
        second = await turn(6, 2, session=first["session"])
        assert second["items"][0]["entity"] == f"block:{source}"
        assert second["session"] == first["session"]
        assert limits[-1] == 30

        selected = await turn(7)
        assert [item["entity"] for item in selected["items"]] == [f"block:{dest}"]
        await close_retrieval_pool()
        continued = await turn(7, 2, session=selected["session"])
        assert continued["items"] == selected["items"]

        incoming = await turn(8)
        assert [item["entity"] for item in incoming["items"]] == [f"block:{dest}"]
        assert incoming["items"][0]["reasons"][0]["direction"] == "in"
        await close_retrieval_pool()
        neighbors = await turn(8, 2, session=incoming["session"])
        assert [item["entity"] for item in neighbors["items"]] == [
          f"block:{source}",
          f"block:{memo}",
        ]
        assert [
          (reason["from"], reason["direction"])
          for item in neighbors["items"]
          for reason in item["reasons"]
        ] == [(f"block:{dest}", "in"), (f"block:{dest}", "out")]
        assert neighbors["items"][0]["reasons"][0]["relation"] == f"relation:{cites}"

        page = await turn(9)
        assert page["items"] is None
        assert page["value"]["total_endpoints"] == 1
        assert page["value"]["has_more"] is False
        proof = page["value"]["paths"][0]
        assert proof["start"] == f"block:{memo}"
        assert proof["walk_count"] == "1"
        assert proof["steps"][0]["relation"].startswith("relation:")
        assert proof["steps"][0]["block"] == f"block:{dest}"
        assert proof["steps"][0]["content"] == "derived_from"
        assert proof["steps"][0]["direction"] == "in"
        assert proof["steps"][1] == {
          "relation": f"relation:{cites}",
          "block": f"block:{source}",
          "content": "cites",
          "direction": "in",
        }
        await close_retrieval_pool()
        resumed = await turn(9, 2, session=page["session"])
        assert resumed["value"] == proof

        paged = await client.post(
          "/retrieval/programs",
          json={
            "script": (
              'all_hits = fetch(features(["lexical", "semantic"], query="回滚"))\n'
              "assert len(all_hits) == 2\n"
              'assert fetch(features(["lexical", "semantic"], query="回滚", '
              "limit=1, offset=1)) == all_hits[1:]\n"
              'assert not fetch(features(["semantic"], query="回滚", offset=1))\n'
              "all_hits"
            )
          },
        )
        assert paged.status_code == 200, paged.text
        sessions.add(UUID(paged.json()["session"]))
        limits.clear()
        probe = await client.post(
          "/retrieval/programs",
          json={
            "script": (
              'q = features(["semantic"], query="迁移", limit=3)\n'
              "saved = fetch(q)\n"
              "fetch(q)\n"
              'features(["semantic"], query="迁移").top(3)'
            )
          },
        )
        assert probe.status_code == 200, probe.text
        sessions.add(UUID(probe.json()["session"]))
        assert limits == [3, 3, 20]
        preserved = await client.post(
          "/retrieval/programs",
          json={"script": "saved", "session": probe.json()["session"]},
        )
        assert preserved.status_code == 200, preserved.text
        assert preserved.json()["session"] == probe.json()["session"]
        assert limits == [3, 3, 20]

        projection = await client.post(
          "/retrieval/programs",
          json={
            "script": (
              'candidates = fetch(features(["lexical"], query="迁移"))\n'
              'idx = project(candidates, lambda hit: hit.title, "semantic")\n1'
            )
          },
        )
        assert projection.status_code == 200, projection.text
        projection_session = projection.json()["session"]
        sessions.add(UUID(projection_session))
        with Session(owner_engine) as db:
          stored = db.get(RetrievalSession, UUID(projection_session))
          assert stored is not None
          assert len(stored.projection_data) > 2
          assert len(stored.snapshot) < 2 * 1024 * 1024
        await close_retrieval_pool()
        resumed = await client.post(
          "/retrieval/programs",
          json={"script": 'idx.search("迁移").top(1)', "session": projection_session},
        )
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["items"][0]["entity"] == f"block:{source}"
        assert resumed.json()["session"] == projection_session

        for field, value in [
          ("version", "incompatible"),
          ("expires_at", datetime(2000, 1, 1, tzinfo=timezone.utc)),
        ]:
          with Session(owner_engine) as db, db.begin():
            row = db.get(RetrievalSession, UUID(second["session"]))
            original = getattr(row, field)
            setattr(row, field, value)
          expired = await client.post(
            "/retrieval/programs", json={"script": "1", "session": second["session"]}
          )
          assert expired.status_code == 410
          assert expired.json() == {
            "kind": "session_expired",
            "message": "会话已过期，请重新开始",
          }
          with Session(owner_engine) as db, db.begin():
            row = db.get(RetrievalSession, UUID(second["session"]))
            setattr(row, field, original)
    finally:
      await close_retrieval_pool()
      owner_engine.dispose()
      with TestSession() as db, db.begin():
        db.connection().execute(
          delete(RetrievalSession).where(col(RetrievalSession.id).in_(sessions))
        )

  async_runner.run(run())


def test_projection_lifetime_across_turns(async_runner, graph_fixture, monkeypatch):
  from inkcre_core.business.retrieval_program import close_retrieval_pool

  source, _, _, _ = graph_fixture
  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.host.MAX_PROJECTION_LEXICAL_BYTES", 96
  )
  app = fastapi.FastAPI()
  app.include_router(ROUTER)
  owner_engine = create_engine(os.environ["MIGRATION_DATABASE_URL"])

  async def run():
    identity = None
    try:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
      ) as client:

        async def turn(script, status=200):
          nonlocal identity
          body = {"script": script}
          if identity:
            body["session"] = str(identity)
          response = await client.post("/retrieval/programs", json=body)
          assert response.status_code == status, response.text
          result = response.json()
          if status == 200:
            saved = UUID(result["session"])
            assert identity is None or saved == identity
            identity = saved
          return result

        def projections():
          with Session(owner_engine) as db:
            stored = db.get(RetrievalSession, identity)
            assert stored is not None
            return set(json.loads(stored.projection_data))

        create = 'idx = project(candidates, lambda hit: "迁移" * 8, "lexical")\n'
        await turn(
          'candidates = fetch(features(["lexical"], query="迁移", limit=1))\n'
          + create
          + 'def retain(index):\n  return lambda: index.search("迁移")\n'
          + 'saved_search = retain(idx)\nquery = idx.search("迁移")\n1'
        )
        (original,) = projections()
        await close_retrieval_pool()
        await turn(create + "saved_search()")
        retained = projections()
        assert len(retained) == 2 and original in retained

        # Replacements at the storage quota keep the old Index rooted by a
        # closure and a Query, while releasing the previous value of idx.
        for _ in range(4):
          replaced = await turn(create + "query.top(1)")
          assert replaced["items"][0]["entity"] == f"block:{source}"
          current = projections()
          assert len(current) == 2 and current & retained == {original}
          retained = current

        failure = await turn(
          'extra = project(candidates, lambda hit: "迁移" * 8, "lexical")\n1', status=429
        )
        assert failure["kind"] == "limit" and failure["limit"] == "projection_size"
        assert projections() == retained

        # Dropping the last reference must also collect a cycle that owns it.
        await turn(
          "cycle = [query]\ncycle.append(cycle)\n"
          "saved_search = None\nquery = None\ncycle = None\n1"
        )
        assert projections() == retained - {original}
        await turn("idx = None\n1")
        assert projections() == set()
    finally:
      await close_retrieval_pool()
      if identity:
        with owner_engine.begin() as db:
          db.execute(delete(RetrievalSession).where(col(RetrievalSession.id) == identity))
      owner_engine.dispose()

  async_runner.run(run())


def test_concurrent_turns_and_failed_turn_leave_one_latest_state(async_runner, monkeypatch):
  from inkcre_core.business.retrieval_program import close_retrieval_pool

  app = fastapi.FastAPI()
  app.include_router(ROUTER)

  async def run():
    identity = None
    try:
      async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
      ) as client:
        opened = await client.post(
          "/retrieval/programs", json={"script": "marker = 0\nmarker"}
        )
        assert opened.status_code == 200, opened.text
        identity = opened.json()["session"]
        with TestSession() as db:
          before = db.get(RetrievalSession, UUID(identity))
          assert before is not None and before.turn == 1
        barrier = asyncio.Barrier(2)
        save = SessionRepository.save

        async def synchronized_save(self, *args):
          await barrier.wait()
          return await save(self, *args)

        async def turn(script):
          return await client.post(
            "/retrieval/programs", json={"script": script, "session": identity}
          )

        with monkeypatch.context() as patch:
          patch.setattr(SessionRepository, "save", synchronized_save)
          results = await asyncio.gather(
            turn("marker = 1\nmarker"), turn("marker = 2\nmarker")
          )
        success, rejected = sorted(results, key=lambda result: result.status_code)
        assert success.status_code == 200, success.text
        assert success.json()["session"] == identity
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["kind"] == "session_conflict"
        failed = await turn("marker = 99\n1 / 0")
        assert failed.status_code == 422, failed.text
        with TestSession() as db:
          current = db.get(RetrievalSession, UUID(identity))
          assert current is not None and current.turn == 2
          assert current.expires_at > before.expires_at
        continued = await turn("marker")
        assert continued.status_code == 200, continued.text
        assert continued.json()["session"] == identity
        assert continued.json()["value"] == success.json()["value"]
    finally:
      await close_retrieval_pool()
      if identity:
        with TestSession() as db, db.begin():
          db.connection().execute(
            delete(RetrievalSession).where(col(RetrievalSession.id) == UUID(identity))
          )

  async_runner.run(run())


def test_foundations_with_program_import_disabled():
  subprocess.run(  # noqa: S603
    [
      sys.executable,
      "-c",
      """
import importlib.abc
import sys

blocked = "inkcre_core.business.retrieval_program"
def is_program(name):
    return name == blocked or name.startswith(blocked + ".")

assert not any(map(is_program, sys.modules))
attempted = []
class ForbidProgram(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if is_program(fullname):
            attempted.append(fullname)
            raise ImportError(f"Unexpected Program import: {fullname}")

sys.meta_path.insert(0, ForbidProgram())
import pytest
code = pytest.main([
    "-q", "-o", "python_functions=program_independent_journey", sys.argv[1],
])
assert not attempted, attempted
assert not any(map(is_program, sys.modules))
raise SystemExit(code)
""",
      f"{Path(__file__).resolve()}::program_independent_journey",
    ],
    check=True,
    timeout=60,
  )


def program_independent_journey(async_runner, graph_fixture, models, monkeypatch):
  import run as web

  monkeypatch.setattr(web, "RUNTIME_STATUS", SimpleNamespace(ready=True))
  source, target, _, relation = graph_fixture

  async def configured():
    return 1

  async def chat(model, messages, tools, tool_choice):
    payload = json.loads(messages[1].content[0].text)
    assert payload["candidates"][0]["relation"] == f"relation:{relation}"
    return AssistantMessage(
      tool_calls=(
        ToolCall(
          id="test-edge",
          tool=tool_choice.tool,
          arguments={
            "weights": [{"relation": f"relation:{relation}", "weight": 0.5}],
            "stop": False,
          },
        ),
      )
    )

  monkeypatch.setattr(
    "inkcre_core.business.graph_retrieval.semantic.configured_decision_model", configured
  )
  monkeypatch.setattr(AIManager, "chat", chat)

  async def run():
    feature = await retrieve_features(
      FeatureQuery(query="迁移 回滚", features=("lexical",))
    )
    assert feature.items[0].entity == f"block:{source}"
    assert feature.items[0].reasons[0].kind == "feature"

    options = ExpansionOptions(direction="out", relation_contents=("cites",))
    hit = await expand(options, {source: 1.0})
    assert hit.items[0].model_dump()["reasons"] == [
      {
        "kind": "structure",
        "source": f"block:{source}",
        "relation": f"relation:{relation}",
        "direction": "out",
      }
    ]
    propagation = PropagationOptions(direction="out", relation_contents=("cites",), depth=1)
    structural = await propagate(propagation, {source: 1.0})
    assert structural.items[0].entity == f"block:{target}"
    assert structural.items[0].reasons[0].kind == "propagation"
    strategy = await SemanticPropagation.create(
      "q", similarity=False, profile=None, use_model=True
    )
    result = await propagate(
      propagation,
      {source: 1.0},
      strategy=strategy,
    )
    assert result.items[0].entity == f"block:{target}" and result.items[0].score == 0.25
    assert result.items[0].model_dump()["reasons"][0]["relations"] == (
      f"relation:{relation}",
    )
    neighborhood = await GraphNavigationRetrievalManager.get_block_neighborhood(source)
    assert neighborhood is not None
    assert relation in {edge.id for edge in neighborhood.graph.relations}
    path = await GraphNavigationRetrievalManager.find_path(
      source, target, contents=("cites",)
    )
    assert path.status == "found" and path.relation_path == (relation,)

    headers = {"Authorization": f"Bearer {create_peer_jwt(web.settings.jwt_secret)}"}
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=web.api_app),
      base_url="http://test",
      headers=headers,
    ) as http:
      for name in ("lexical", "semantic"):
        response = await http.post(
          "/retrieval/features", json={"query": "迁移 回滚", "features": [name]}
        )
        assert response.status_code == 200, response.text
        hit = response.json()["items"][0]
        assert hit["entity"] == f"block:{source}"
        reason = hit["reasons"][0]
        assert reason["feature"] == name
        if name == "lexical":
          assert reason["matches_total"] == 1
          assert reason["evidence"]["kind"] == "label_substring"
        else:
          assert reason["score"] == pytest.approx(1.0)

    sink = MCPSink(SinkModel(id=1, type="core.mcp.v1", config={"pat": "test-only"}))
    async with Client(sink._create_server(), mode="legacy") as client:
      for feature in ("lexical", "semantic"):
        response = await client.call_tool(
          "query", {"query": "迁移 回滚", "features": [feature]}
        )
        assert not response.is_error and response.structured_content is not None, response
        body = response.structured_content
        assert not body["errors"]
        hit = body["results"][0]
        assert hit["entity"] == f"block:{source}"
        assert hit["reasons"][0]["kind"] == "feature"
        assert hit["reasons"][0]["feature"] == feature

  async_runner.run(run())


def test_program_pages_across_seed_evidence_and_scan_boundaries(async_runner, monkeypatch):
  from inkcre_core.business.retrieval_program import (
    close_retrieval_pool,
    run_retrieval_program,
  )
  from inkcre_core.schemas.retrieval_program import RetrievalProgramRequest

  resolver = "test.paged.v1"
  monkeypatch.setitem(ResolverManager.RESOLVER_CLS, resolver, TextResolver)
  with TestSession() as db, db.begin():
    blocks = seed_blocks(
      (
        BlockForm(resolver=resolver, content="pageable" if i else "一" * 12000 + "尾页")
        for i in range(503)
      ),
      db,
    )
    ids = [block.id or 0 for block in blocks]
    assert all(ids)
    for target in ids[1:104]:
      seed_relation(ids[0], target, "fan", db)
    seed_relation(ids[50], ids[-1], "unique", db)
    seed_relation(ids[0], ids[-1], "end", db)

  sessions = set()

  async def run():
    report = await LexicalRetrievalManager.rebuild(
      LexicalMaintenanceOptions(
        max_records=len(ids),
        after_block=ids[0] - 1,
        rebuild_cutoff=datetime.now(timezone.utc),
      )
    )
    assert report.indexed == len(ids)

    async def check(script):
      result = await run_retrieval_program(RetrievalProgramRequest(script=script))
      sessions.add(result.session)
      return result

    source = f'scan(Block.resolver == "{resolver}", limit=1)'
    partial = await check(
      'seeds = fetch(features(["lexical", "semantic"], query="pageable", limit=51))\n'
      'hits(seeds).expand(Relation.content == "unique")'
    )
    assert [item.entity for item in partial.items or ()] == [f"block:{ids[-1]}"]
    (diagnostic,) = partial.diagnostics
    assert diagnostic.feature_error and diagnostic.feature_error.feature == "semantic"
    assert diagnostic.feature_error.code == "unavailable"
    # The only applicable edge belongs to seed 51.
    seeds = f'scan(Block.resolver == "{resolver}", limit=51)'
    unique = await check(f'{seeds}.expand(Relation.content == "unique")')
    assert [item.entity for item in unique.items or ()] == [f"block:{ids[-1]}"]
    # Graph pages are selected after ranking, also with a custom conduct function.
    for operation in (
      'expand(via=Relation.content == "fan", offset=100)',
      'propagate(via=Relation.content == "fan", offset=100)',
      'propagate(via=Relation.content == "fan", offset=100, conduct=lambda e: 0.5)',
    ):
      last = await check(f"{source}.{operation}")
      assert [item.entity for item in last.items or ()] == [
        f"block:{key}" for key in ids[101:104]
      ]
    tail = await check(f'scan(Block.resolver == "{resolver}", limit=5, offset=500)')
    assert [item.entity for item in tail.items or ()] == [
      f"block:{key}" for key in ids[500:]
    ]
    text = await check(f"fetch({source})[0].text(offset=12000, length=20)")
    assert text.value == "尾页"
    # A post-filtered page can be empty and still carry a usable position.
    edges = await check(
      f"h = fetch({source})[0]\n"
      'via = (Relation.content == "end") | (Relation.content == "missing")\n'
      "a = h.edge_page(via=via, limit=100)\n"
      "assert not a.edges and a.next_cursor\n"
      "h.edge_page(via=via, limit=100, cursor=a.next_cursor)"
    )
    assert edges.value == {
      "edges": [
        {"source": f"block:{ids[0]}", "target": f"block:{ids[-1]}", "content": "end"}
      ],
      "next_cursor": None,
    }
    lexical = await check('features(["lexical"], query="pageable", limit=100, offset=500)')
    assert [item.entity for item in lexical.items or ()] == [
      f"block:{key}" for key in ids[-2:]
    ]
    evidence = await check(
      f'features(["lexical"], query="pageable", evidence_for={ids[-1]})'
    )
    assert [item.entity for item in evidence.items or ()] == [f"block:{ids[-1]}"]
    projection = await check(
      f"docs = fetch({seeds})\n"
      'index = project(docs, lambda hit: "token", kind="lexical")\n'
      'index.search("token", offset=50)'
    )
    assert [item.entity for item in projection.items or ()] == [f"block:{ids[50]}"]

  try:
    async_runner.run(run())
  finally:
    async_runner.run(close_retrieval_pool())
    with TestSession() as db, db.begin():
      db.connection().execute(
        delete(RetrievalSession).where(col(RetrievalSession.id).in_(sessions))
      )
      db.connection().execute(delete(BlockModel).where(col(BlockModel.id).in_(ids)))
