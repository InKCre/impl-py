from datetime import datetime, timedelta, timezone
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
)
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

  async def embed(_cls, model, inputs, dimensions, *, records=None):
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


def test_six_scripts_and_restore_via_http(async_runner, graph_fixture, models, monkeypatch):
  from inkcre_core.business.retrieval_program import close_retrieval_pool

  async def decision_model():
    return models

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.host.configured_decision_model", decision_model
  )
  source, dest, memo, _ = graph_fixture
  app = fastapi.FastAPI()
  app.include_router(ROUTER)
  owner_engine = create_engine(os.environ["MIGRATION_DATABASE_URL"])

  async def run():
    sessions = []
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
          sessions.append(UUID(result["session"]))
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
        assert second["session"] != first["session"]

        projection = await client.post(
          "/retrieval/programs",
          json={
            "script": (
              'candidates = fetch(lexical("迁移"))\n'
              'idx = project(candidates, lambda hit: hit.title, "semantic")\n1'
            )
          },
        )
        assert projection.status_code == 200, projection.text
        projection_session = projection.json()["session"]
        sessions.append(UUID(projection_session))
        with Session(owner_engine) as db:
          stored = db.get(RetrievalSession, sessions[-1])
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
        sessions.append(UUID(resumed.json()["session"]))

        for field, value in [
          ("version", "incompatible"),
          ("expires_at", datetime.now(timezone.utc) - timedelta(seconds=1)),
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
      lexical_result = await http.post(
        "/lexical-retrieval/targets", json={"query": "迁移 回滚"}
      )
      assert lexical_result.status_code == 200, lexical_result.text
      lexical_hit = lexical_result.json()["groups"][0]
      assert lexical_hit["block"]["id"] == source
      assert lexical_hit["matches_total"] == 1
      assert lexical_hit["matches"][0]["evidence"] == "label_substring"
      semantic_result = await http.post("/retrieval/semantic", json={"query": "迁移 回滚"})
      assert semantic_result.status_code == 200, semantic_result.text
      semantic_hit = semantic_result.json()["matches"][0]
      assert semantic_hit["type"] == "block" and semantic_hit["entity"]["id"] == source
      assert semantic_hit["score"] == pytest.approx(1.0)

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
