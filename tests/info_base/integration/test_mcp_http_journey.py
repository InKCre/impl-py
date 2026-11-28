"""Product journey over TCP: lifecycle/PAT → meta → exact query → open → read.

Graph corpus uses producer commands and PostgreSQL byte storage. Both real retrieval
owners maintain their own indices; only the graph-blind AI dialect is deterministic.
The journey uses a private copy of the migrated disposable PostgreSQL database.
"""

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import socket
import uuid

import fastapi
import httpx
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
import pydantic
import pytest
import sqlalchemy
import sqlmodel
import uvicorn

from app.business.sink import SinkManager
from app.business.sink.mcp import MCPSink
from app.core import CoreMiddleware
from app.routes import lexical_retrieval, retrieval, semantic_retrieval
from inkcre_core import current_core
from inkcre_core.business.ai import AIManager
from inkcre_core.business.ai.contracts import AIDialectAdapter
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.commands import submit_graph
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver.text import TextResolver
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  EmbeddingCapability,
  EmbeddingProfileModel,
)
from inkcre_core.schemas.info_base import GraphBlockForm, GraphForm, GraphRelationForm
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.lexical_retrieval import LexicalRetrievalRequest
from inkcre_core.schemas.semantic_retrieval import (
  SemanticRetrievalRequest,
  VectorRetrievalOptions,
)
from tests import database

pytestmark = [
  pytest.mark.integration,
  pytest.mark.usefixtures("isolated_database_runtime"),
  pytest.mark.skipif(
    not os.getenv("INKCRE_TEST_DATABASE_URL"),
    reason="requires an explicitly selected disposable PostgreSQL runtime",
  ),
]

TOOLS = {
  "meta_discover",
  "query",
  "open_entities",
  "read_blocks",
  "expand_entities",
  "find_path",
  "resolver_methods",
  "invoke_resolver_methods",
}
NEEDLE = "quartzneedle"


def test_mounted_http_metadata_query_read_and_prefiltered_ranking(monkeypatch, caplog):
  # Isolate process-local registries/resources, not domain behavior.
  monkeypatch.setattr(SinkManager, "_running", {})
  monkeypatch.setattr(SinkManager, "_locks", {})
  monkeypatch.setattr(SinkManager, "_app", None)
  monkeypatch.setattr(SinkManager, "_SINK_CLASSES", {"core.mcp.v1": MCPSink})
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})
  monkeypatch.setattr(AIManager, "_DIALECTS", {})
  register_core_resolvers()

  class DistractorResolver(TextResolver, rso_type="test.distractor.v1"):
    """A second text identity with highly ranked nonmatching Blocks."""

  class Config(pydantic.BaseModel):
    pass

  calls = []

  @AIManager.register_dialect(
    "test.mcp-journey.v1", description="Deterministic vectors", config_model=Config
  )
  class DeterministicEmbedding(AIDialectAdapter):
    supported_input_modalities = {"embedding": frozenset({"text"})}

    async def embed(self, config, native_model_id, inputs, dimensions):
      assert dimensions == 3
      calls.extend(inputs)

      def vector(text):
        if text == NEEDLE or "property:\n" in text:
          return (1.0, 0.0, 0.0)
        if "Target evidence" in text:
          return (0.6, 0.8, 0.0)
        if NEEDLE in text:
          return (0.99, 0.1, 0.0)
        return (0.0, 0.0, 1.0)

      return tuple(vector(text) for text in inputs)

    async def chat(self, *args, **kwargs):
      raise AssertionError("No chat in discovery/query")

  async def scenario():
    core = current_core()
    pat = uuid.uuid4().hex
    server_task = None
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    ready = asyncio.Event()

    class ReadyServer(uvicorn.Server):
      async def startup(self, sockets=None):
        await super().startup(sockets)
        ready.set()

    @asynccontextmanager
    async def lifespan(app):
      with core.bind():
        await SinkManager.startup(app, core.options.peer_id)
        try:
          yield
        finally:
          await SinkManager.shutdown()

    app = fastapi.FastAPI(lifespan=lifespan)
    app.add_middleware(CoreMiddleware, core=core)
    # Exercise existing ordinary and inbound forwarding with the same real owners.
    app.include_router(retrieval.ROUTER)
    app.include_router(lexical_retrieval.ROUTER)
    app.include_router(semantic_retrieval.ROUTER)
    server = ReadyServer(uvicorn.Config(app, log_level="error", lifespan="on"))
    # Uvicorn's normal handler does not propagate to pytest's root log capture.
    transport_logger = logging.getLogger("uvicorn.error")
    transport_logger.addHandler(caplog.handler)
    try:
      with core.bind():
        await StorageManager.setup_builtin_storages_async()
        await AIManager.sync_dialects_async()
        # AI registry facts are fixtures, not graph/retrieval-index inserts.
        with database.TEST_ENGINE.begin() as connection:
          provider = connection.execute(
            sqlalchemy.insert(AIProviderModel)
            .values(name="MCP journey", dialect="test.mcp-journey.v1", config={})
            .returning(sqlmodel.col(AIProviderModel.id))
          ).scalar_one()
          model = connection.execute(
            sqlalchemy.insert(AIModelModel)
            .values(
              provider=provider,
              native_model_id="deterministic",
              capabilities=(
                EmbeddingCapability(
                  input_modalities=["text"], output_modalities=["vector"]
                ),
              ),
            )
            .returning(sqlmodel.col(AIModelModel.id))
          ).scalar_one()
          profile = connection.execute(
            sqlalchemy.insert(EmbeddingProfileModel)
            .values(name="MCP journey", ai_model=model, dimensions=3)
            .returning(sqlmodel.col(EmbeddingProfileModel.id))
          ).scalar_one()
        await DeploymentConfigService.replace(
          "semantic_retrieval",
          "core.semantic_retrieval.config.v1",
          {"default_profile": profile},
        )
        storages = await StorageManager.discover_instances(limit=100)
        storage_id = next(
          row["id"] for row in storages if row["type"] == "postgresql_binary"
        )
        assert storage_id < 0
        storage = await StorageManager.get_storage_async(storage_id)
        assert isinstance(storage, WritableStorage)
        contents = [f"Target evidence {i} " + "context " * 40 + NEEDLE for i in range(2)]
        async with graph_uow() as uow:
          pointers = [
            await storage.create_content(text.encode(), uow.storage) for text in contents
          ]
          storage_only = await storage.create_content(NEEDLE.encode(), uow.storage)
        graph = GraphForm(
          blocks=tuple(
            [
              GraphBlockForm(
                id=-(i + 1), resolver="core.text.v1", storage=storage_id, content=pointer
              )
              for i, pointer in enumerate(pointers)
            ]
            + [
              GraphBlockForm(
                id=-(i + 3),
                resolver="test.distractor.v1",
                content=f"{NEEDLE} distractor {i}",
              )
              for i in range(2)
            ]
            + [
              GraphBlockForm(id=-5, resolver="core.text.v1", content=NEEDLE),
              GraphBlockForm(
                id=-6,
                resolver="test.distractor.v1",
                storage=storage_id,
                content=storage_only,
              ),
            ]
          ),
          relations=(GraphRelationForm(from_=-3, to_=-4, content="supports"),),
        )
        mapping = {row.local_id: row.id for row in (await submit_graph(graph)).blocks}
        target_ids = {mapping[-1], mapping[-2]}
        lexical = await LexicalRetrievalManager.maintain()
        semantic = await SemanticRetrievalManager.maintain()
        assert lexical.failed == semantic.failed == 0
        # Created after maintenance: condition queries must still find this Block.
        unindexed = (
          (
            await submit_graph(
              GraphForm(
                blocks=(
                  GraphBlockForm(
                    id=-1, resolver="core.text.v1", storage=storage_id, content=pointers[0]
                  ),
                )
              )
            )
          )
          .blocks[0]
          .id
        )
        expected_condition_ids = target_ids | {unindexed}

        server_task = asyncio.create_task(server.serve(sockets=[listener]))
        await asyncio.wait_for(ready.wait(), timeout=10)
        sink = await SinkManager.create("core.mcp.v1", config={"pat": pat})
        assert sink.id is not None
        sink_id = sink.id
        base = f"http://127.0.0.1:{port}"
        url = f"{base}/sinks/{sink_id}/mcp"
        async with httpx.AsyncClient() as http:
          assert (
            await http.post(url, headers={"Authorization": f"Bearer {pat}"}, json={})
          ).status_code == 404
        await SinkManager.enable(sink_id, core.options.peer_id)
        async with httpx.AsyncClient() as http:
          for headers in ({}, {"Authorization": "Bearer wrong"}):
            assert (await http.post(url, headers=headers, json={})).status_code == 401
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {pat}"}) as http:
          async with Client(
            streamable_http_client(url, http_client=http), mode="legacy"
          ) as client:
            assert {tool.name for tool in (await client.list_tools()).tools} == TOOLS

            async def call(tool, **arguments):
              response = await client.call_tool(tool, arguments)
              assert not response.is_error, response
              assert response.structured_content is not None
              return response.structured_content

            storages = await call("meta_discover", collection="storages")
            discovered_storage = next(
              row["id"] for row in storages["results"] if row["type"] == "postgresql_binary"
            )
            assert discovered_storage == storage_id
            storage_filter = {"storage": {"eq": discovered_storage}}
            resolver_filter = {"resolver": {"eq": "core.text.v1"}}
            and_filter = {**storage_filter, **resolver_filter}
            # Each single predicate admits a higher-ranked Block the conjunction rejects.
            ranked_cases = (
              (storage_filter, {mapping[-6], min(target_ids)}),
              (resolver_filter, {mapping[-5], min(target_ids)}),
              (and_filter, target_ids),
            )
            provider_calls = len(calls)
            for filters, expected_ids in (
              (storage_filter, expected_condition_ids | {mapping[-6]}),
              (resolver_filter, expected_condition_ids | {mapping[-5]}),
              (and_filter, expected_condition_ids),
            ):
              rows, cursor = [], None
              while True:
                page = await call("query", filters=filters, limit=1, cursor=cursor)
                assert all(
                  "score" not in row and "evidence" not in row for row in page["results"]
                )
                rows.extend(page["results"])
                cursor = page["next_cursor"]
                if cursor is None:
                  break
              assert [row["id"] for row in rows] == sorted(expected_ids)
            assert len(calls) == provider_calls
            refs = [f"block:{identity}" for identity in sorted(target_ids)]
            opened = await call("open_entities", entities=refs)
            assert [row["entity"] for row in opened["results"]] == refs
            read = await call("read_blocks", blocks=sorted(target_ids), content="solved")
            assert {row["content"] for row in read["results"]} == set(contents)
            path = await call(
              "find_path", from_block=mapping[-3], to_block=mapping[-4], direction="out"
            )
            assert path["status"] == "found"
            assert path["block_path"] == [mapping[-3], mapping[-4]]
            expanded = await call("expand_entities", entities=[f"block:{mapping[-3]}"])
            assert {row["id"] for row in expanded["results"][0]["graph"]["blocks"]} == {
              mapping[-3],
              mapping[-4],
            }
            for mode in ("lexical", "semantic"):
              wide = await call("query", query=NEEDLE, modes=[mode], limit=5)
              ranked = [row["entity"] for row in wide["results"]]
              assert len(ranked) >= 3 and not set(refs).intersection(ranked[:3])
              if mode == "semantic":
                assert any(entity.startswith("relation:") for entity in ranked)
              for filters, expected_ids in ranked_cases:
                result = await call(
                  "query", query=NEEDLE, modes=[mode], filters=filters, limit=2
                )
                assert result["mode_errors"] == []
                assert sorted(row["entity"] for row in result["results"]) == sorted(
                  f"block:{identity}" for identity in expected_ids
                )

            # Public invalid inputs and branch boundaries, including strict ID predicates.
            for arguments in (
              {},
              {"filters": {}},
              {"filters": and_filter, "modes": []},
              {"query": NEEDLE},
              {"query": NEEDLE, "modes": []},
              {"query": NEEDLE, "modes": ["lexical"], "limit": 21},
            ):
              failed = await client.call_tool("query", arguments)
              assert failed.is_error
              assert failed.structured_content["error"]["code"] == "invalid_arguments"
            for filters, error_type in (
              ({"storage": {"eq": True}}, "int_type"),
              ({"storage": {"eq": "-1"}}, "int_type"),
              ({"storage": {"eq": None}}, "int_type"),
              ({"storage": {"eq": 2**31}}, "less_than_equal"),
              ({"resolver": {"ne": "core.text.v1"}}, "extra_forbidden"),
              ({"content": {"eq": "secret"}}, "extra_forbidden"),
            ):
              failed = await client.call_tool("query", {"filters": filters})
              assert failed.is_error
              diagnostic = failed.content[0].model_dump()["text"]
              assert "validation error" in diagnostic
              assert f"[type={error_type}," in diagnostic
            for collection in ("sources", "blocks"):
              failed = await client.call_tool("meta_discover", {"collection": collection})
              assert failed.is_error
              diagnostic = failed.content[0].model_dump()["text"]
              assert "collection" in diagnostic and "[type=literal_error," in diagnostic

        # Exact SDK request JSON, ordinary routes and non-delegating inbounds retain
        # each single filter as well as AND; null predicate serialization would fail.
        async with httpx.AsyncClient(base_url=base) as http:
          for filters, expected_ids in ranked_cases:
            typed = BlockQueryFilters.model_validate(filters)
            lexical_request = LexicalRetrievalRequest(query=NEEDLE, limit=2, filters=typed)
            semantic_request = SemanticRetrievalRequest(
              query=NEEDLE, options=VectorRetrievalOptions(limit=2, filters=typed)
            )
            for path in ("/retrieval/lexical", "/lexical-retrieval"):
              response = await http.post(path, json=lexical_request.model_dump(mode="json"))
              assert response.status_code == 200, response.text
              assert {
                row["block"]["id"] for row in response.json()["matches"]
              } == expected_ids
            for path in ("/retrieval/semantic", "/semantic-retrieval"):
              response = await http.post(
                path, json=semantic_request.model_dump(mode="json")
              )
              assert response.status_code == 200, response.text
              assert {
                row["entity"]["id"] for row in response.json()["matches"]
              } == expected_ids
        await SinkManager.disable(sink_id, core.options.peer_id)
        async with httpx.AsyncClient() as http:
          assert (
            await http.post(url, headers={"Authorization": f"Bearer {pat}"}, json={})
          ).status_code == 404
          # The ordinary DB-backed Core API remains usable with the Sink disabled.
          healthy = await http.get(f"{base}/embedding-profiles/{profile}")
          assert healthy.status_code == 200 and healthy.json()["id"] == profile
        await SinkManager.enable(sink_id, core.options.peer_id)
        # A fresh transport/client must initialize again at the exact same URL.
        async with httpx2.AsyncClient(
          headers={"Authorization": f"Bearer {pat}"}, trust_env=False
        ) as http:
          async with Client(
            streamable_http_client(url, http_client=http), mode="legacy"
          ) as reconnected:
            assert {tool.name for tool in (await reconnected.list_tools()).tools} == TOOLS

        shutdown_start = len(caplog.records)
        server.should_exit = True
        await asyncio.wait_for(server_task, timeout=10)
        # Observe the closed endpoint and ordinary diagnostics before fallback cleanup.
        async with httpx.AsyncClient(trust_env=False, timeout=2) as http:
          with pytest.raises(httpx.ConnectError):
            await http.post(url, headers={"Authorization": f"Bearer {pat}"}, json={})
        shutdown_errors = [
          record.getMessage()
          for record in caplog.records[shutdown_start:]
          if record.levelno >= logging.ERROR
        ]
        assert not shutdown_errors, shutdown_errors
    finally:
      server.should_exit = True
      try:
        if server_task is not None:
          await asyncio.wait_for(server_task, timeout=10)
      finally:
        transport_logger.removeHandler(caplog.handler)
        listener.close()
        with core.bind():
          await SinkManager.shutdown()

  asyncio.run(scenario())
