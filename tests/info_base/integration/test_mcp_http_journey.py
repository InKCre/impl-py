"""Product journey over TCP: lifecycle/PAT → meta → exact query → open → read.

Graph corpus uses producer commands and PostgreSQL byte storage. Both real retrieval
owners maintain their own indices; only the graph-blind AI dialect is deterministic.
The private schema lives exclusively in the explicitly selected disposable database.
"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from unittest.mock import patch
import datetime
import json
import logging
import uuid

import fastapi
import httpx
import pydantic
import pytest
import sqlalchemy
import sqlmodel
import uvicorn

from app.business.sink import SinkManager
from app.business.sink.mcp import MCPSink
from app.business.sink.skill import SKILL_URI
from app.core import CoreMiddleware
from app.routes import retrieval
from inkcre_core.business.ai import AIManager
from inkcre_core.business.ai.contracts import AIDialectAdapter
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.commands import submit_graph
from inkcre_core.business.info_base.resolver import ResolverManager, register_core_resolvers
from inkcre_core.business.info_base.resolver.text import TextResolver
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_REBUILD_JOB_TYPE,
  LexicalRetrievalManager,
)
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.business.source import (
  SearchableSource,
  SourceBase,
  SourceManager,
  SourceSearchHit,
  SourceSearchPage,
  SourceTextSearchInput,
)
from inkcre_core.libs.obsrv.log_record import TRACE_ID
from inkcre_core.libs.obsrv.runtime import _METADATA
from inkcre_core.persistence.lexical_retrieval.repository import LexicalRepository
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.ai import (
  AIModelModel,
  AIProviderModel,
  EmbeddingCapability,
  EmbeddingProfileModel,
)
from inkcre_core.schemas.extension import ExtensionModel
from inkcre_core.schemas.info_base import GraphBlockForm, GraphForm, GraphRelationForm
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.query import BlockQueryFilters
from inkcre_core.schemas.job import JobModel, JobStatus, JobTypeModel
from inkcre_core.schemas.lexical_retrieval import LexicalRetrievalRequest
from inkcre_core.schemas.semantic_retrieval import (
  SemanticRetrievalRequest,
  VectorRetrievalOptions,
)
from inkcre_core.schemas.source import SourceModel, SourceTypesModel
from tests.database import required_id
from tests.loopback import serve
from tests.mcp_support import connect_mcp, mcp_database

pytestmark = pytest.mark.database

TOOLS = {
  "meta_discover",
  "query",
  "run_retrieval_program",
  "open_entities",
  "read_blocks",
  "expand_entities",
  "find_path",
  "resolver_methods",
  "invoke_resolver_methods",
  "system_resources",
  "lexical_index_status",
  "submit_lexical_maintenance",
}
NEEDLE = "quartzneedle"
UNINDEXED_NEEDLE = "mcpmaintenanceonly"


async def _check_ranked_pages(call):
  rankings = {}
  for features in (["lexical"], ["semantic"], ["lexical", "semantic"]):
    query = partial(call, "query", query=NEEDLE, features=features)
    full = await query(limit=100)
    assert not full["errors"] and not full["next_cursor"]
    assert len(full["results"]) > 4
    first = await query(limit=1)
    cursor = first["next_cursor"]
    assert cursor and NEEDLE not in cursor
    rows = list(first["results"])
    while cursor:
      page = await query(limit=3, cursor=cursor)
      assert page["results"] and not page["errors"]
      rows.extend(page["results"])
      assert len(rows) <= len(full["results"])
      cursor = page["next_cursor"]
    assert rows == full["results"]
    assert len({row["entity"] for row in rows}) == len(rows)
    rankings[tuple(features)] = rows

  # Independent oracle: compute contributions from the complete single-feature lists.
  expected: dict[str, float] = {}
  for feature in ("lexical", "semantic"):
    for rank, row in enumerate(rankings[(feature,)], 1):
      assert row["reasons"][0]["rank"] == rank
      ref = row["entity"]
      expected[ref] = expected.get(ref, 0) + 1 / (60 + rank)
  merged = rankings[("lexical", "semantic")]
  assert {row["entity"]: row["score"] for row in merged} == pytest.approx(expected)
  assert [row["score"] for row in merged] == sorted(expected.values(), reverse=True)
  return first["next_cursor"]


@dataclass(frozen=True)
class _Peer:
  id: uuid.UUID
  profile: int
  source_id: int
  collection_ids: list[int]
  source_secret: str
  pat: str


def _seed_peer(owner: sqlalchemy.Engine, peer_id: uuid.UUID) -> _Peer:
  source_secret = uuid.uuid4().hex
  with sqlmodel.Session(owner) as db, db.begin():

    def insert(
      row: AIProviderModel | AIModelModel | EmbeddingProfileModel | SourceModel | JobModel,
    ) -> int:
      db.add(row)
      db.flush()
      return required_id(row.id)

    provider = insert(
      AIProviderModel(name="MCP journey", dialect="test.mcp-journey.v1", config={})
    )
    model = insert(
      AIModelModel(
        provider=provider,
        native_model_id="deterministic",
        capabilities=(
          EmbeddingCapability(input_modalities=["text"], output_modalities=["vector"]),
        ),
      )
    )
    profile = insert(
      EmbeddingProfileModel(name="MCP journey", ai_model=model, dimensions=3)
    )
    db.add(
      ExtensionModel(
        name="test/telegram",
        nickname="Telegram fixture",
        config={"token": source_secret},
        state={"private": source_secret},
        installations={
          str(peer_id): {
            "distribution": "python",
            "version": "1.0.0",
            "enabled": True,
            "config_schema": {"private": source_secret},
            "source_repository": None,
          },
        },
      )
    )
    db.add(ExtensionModel(name="test/unselected"))
    telegram_type = "extensions.telegram.source.Source"
    db.add(SourceTypesModel(id=telegram_type, description="Telegram Source"))
    db.flush()
    source = SourceModel(
      type=telegram_type,
      config={"bot_token": source_secret, "bound_user_id": 17},
      state={"bot_id": 91, "last_update_id": 200, "private": source_secret},
    )
    source_id = insert(source)
    now = datetime.datetime.now(datetime.UTC)
    collection_ids = []
    for _ in range(2):
      job = JobModel(
        type="core.source.collect.v1",
        parameters={"source": source_id, "config": {"token": source_secret}},
        status=JobStatus.FINISHED,
        timeout_seconds=30,
        started_at=now,
        closed_at=now,
        state={
          "counts": {"saved": 0, "failed": 0},
          "diagnostics": [{"scope": "private", "message": source_secret}] * 21
          + [{"update_id": 200, "scope": "acknowledgement", "message": source_secret}],
        },
      )
      collection_ids.append(insert(job))
    return _Peer(
      peer_id, profile, source_id, collection_ids, source_secret, uuid.uuid4().hex
    )


async def _call(client, tool, **arguments):
  response = await client.call_tool(tool, arguments)
  assert not response.is_error, response
  assert response.structured_content is not None
  if tool == "query":
    assert (
      json.loads(response.content[0].model_dump()["text"]) == response.structured_content
    )
  return response.structured_content


async def _check_maintenance(client, owner, events, unavailable_label, unindexed):
  call = partial(_call, client)

  async def read_job(job_id):
    (job,) = (await call("system_resources", collection="jobs", id=str(job_id)))["results"]
    return job

  async def wait_for_terminal(job_id):
    async with asyncio.timeout(5):
      while True:
        job = await read_job(job_id)
        if job["status"] not in ("pending", "running"):
          return job
        await asyncio.sleep(0.02)

  with owner.begin() as connection:
    connection.execute(
      sqlalchemy.delete(JobTypeModel).where(
        sqlmodel.col(JobTypeModel.id) == LEXICAL_REBUILD_JOB_TYPE
      )
    )
  status = await call("lexical_index_status")
  assert status["rebuild"]["job_type_installed"] is False
  unavailable = await client.call_tool(
    "submit_lexical_maintenance", {"operation": "rebuild"}
  )
  assert unavailable.is_error
  assert events[-1]["reason"] == "missing_job_type"
  assert unavailable.structured_content["error"]["code"] == "unavailable"
  await JobManager.sync_job_types()

  with owner.begin() as connection:
    connection.execute(
      sqlalchemy.update(BlockModel)
      .where(sqlmodel.col(BlockModel.id) == unavailable_label)
      .values(content="updated distractor", updated_at=sqlalchemy.func.now())
    )
  response = await call("submit_lexical_maintenance", operation="maintain")
  created = response["job"]
  assert created["status"] == "pending"
  assert (await read_job(created["id"]))["status"] == "pending"
  assert (await call("lexical_index_status"))["maintain"]["pending"] == created
  JobManager.start()
  try:
    assert await JobManager.run(created["id"])
    executed = await wait_for_terminal(created["id"])
    assert executed["status"] == "finished"
    assert executed["state"]["indexed"] >= 1
    assert executed["state"]["unavailable"] >= 1
    assert executed["state"]["failed"] == 1
    assert {
      "block": unavailable_label,
      "outcome": "failed",
      "reason": "projection_failed",
    } in executed["state"]["diagnostics"]

    recovered = await call("query", query=UNINDEXED_NEEDLE, features=["lexical"])
    assert [row["entity"] for row in recovered["results"]] == [f"block:{unindexed}"]

    previous = await JobManager.create(
      LEXICAL_REBUILD_JOB_TYPE, {"options": {"max_records": 1}}
    )
    assert previous.id is not None
    assert await JobManager.run(previous.id)
    response = await call(
      "submit_lexical_maintenance",
      operation="rebuild",
      continue_from_job=previous.id,
    )
    created = response["job"]
    assert created["status"] == "pending"
    executed = await wait_for_terminal(created["id"])
    assert executed["status"] == "finished"
    assert executed["state"]["indexed"] > 0
    assert executed["parameters"]["options"]["after_block"] > 0
  finally:
    await JobManager.shutdown()

  await submit_graph(
    GraphForm(blocks=(GraphBlockForm(id=-1, resolver="test.mcp-slow.v1", content="slow"),))
  )
  invalid_parameter = uuid.uuid4().hex
  timed_job = (await call("submit_lexical_maintenance", operation="maintain"))["job"]
  invalid_job = (await call("submit_lexical_maintenance", operation="maintain"))["job"]
  with owner.begin() as connection:
    connection.execute(
      sqlalchemy.update(JobModel)
      .where(sqlmodel.col(JobModel.id) == timed_job["id"])
      .values(timeout_seconds=1)
    )
    connection.execute(
      sqlalchemy.update(JobModel)
      .where(sqlmodel.col(JobModel.id) == invalid_job["id"])
      .values(parameters={"options": {"max_records": invalid_parameter}})
    )
  JobManager.start()
  try:
    await JobManager.check()
    failed = await wait_for_terminal(invalid_job["id"])
    assert failed["status"] == "failed"
    assert failed["failure"]["code"] == "invalid_parameters"
    assert failed["failure_details_recorded"] is True
    assert invalid_parameter not in json.dumps(failed)
    timed_out = await wait_for_terminal(timed_job["id"])
    assert timed_out["status"] == "timed_out"
    assert timed_out["failure"]["code"] == "timed_out"
    assert timed_out["timeout_seconds"] == 1
    status = await call("lexical_index_status")
    assert status["maintain"]["latest"]["id"] == invalid_job["id"]
    assert status["maintain"]["latest"]["failure"]["code"] == "invalid_parameters"
    assert status["coverage"]["missing"] is True
    assert status["maintain"]["pending"] is None
    assert status["maintain"]["running"] is None
  finally:
    await JobManager.shutdown()


async def _check_source_search(call, events, anchor, mapping, source_limits):
  query = partial(call, "query", query=NEEDLE, features=["lexical"])
  anchor_page = await call("query", filters={"resolver": {"eq": "core.source.v1"}})
  assert [row["id"] for row in anchor_page["results"]] == [anchor.id]
  methods = await call(
    "resolver_methods", blocks=[mapping[-8], anchor.id, mapping[-1], anchor.id]
  )
  assert methods["errors"][0]["resolver"] == "legacy/unloaded"
  (external,) = methods["external_reads"]
  assert external["block"] == anchor.id
  (method,) = external["methods"]
  assert method["accepts_text_query"]
  assert "organization" in method["input_schema"]["required"]
  options = {"organization": "example"}
  direct = await call(
    "invoke_resolver_methods",
    calls=[
      {
        "block": anchor.id,
        "method": method["name"],
        "arguments": {**options, "query": NEEDLE},
      }
    ],
  )
  (native,) = direct["results"]
  assert "resource" not in native
  assert native["result"]["hits"][0]["locator"] == {"repository": 42}
  scope = {"block": anchor.id, "options": options}
  remote = await query(
    query=f"  {NEEDLE}  ", source_scopes=[scope], include_info_base=False
  )
  assert remote["results"] == []
  assert events[-1]["outcome"] == "success"
  assert events[-1]["inkcre.mcp.source_hit_count"] == 1
  assert "lexical_index_coverage" not in remote
  assert remote["source_results"] == [native["result"]]
  for limit, include_local in ((1, True), (20, True), (21, False), (50, True)):
    page = await query(limit=limit, source_scopes=[scope], include_info_base=include_local)
    assert page["source_results"] == [native["result"]]
    assert source_limits[-1] == limit
    assert bool(page["results"]) == include_local
    assert events[-1]["outcome"] == "success"
  paged = {"block": anchor.id, "options": {"organization": "paged"}}
  more = await query(source_scopes=[scope, paged])
  assert more["source_results"][0]["next_cursor"] is None
  token = more["source_results"][1]["next_cursor"]
  assert token and events[-1]["inkcre.mcp.next_page_count"] == 1
  last = await query(
    source_scopes=[{**paged, "cursor": token}],
    include_info_base=False,
  )
  assert last["source_results"][0]["hits"] == native["result"]["hits"]
  assert last["source_results"][0]["next_cursor"] is None
  failed_sources = await query(
    source_scopes=[
      {"block": mapping[-1]},
      {"block": anchor.id, "options": {"organization": "unavailable"}},
    ],
    include_info_base=False,
  )
  assert events[-1]["outcome"] == "error"
  assert events[-1]["inkcre.mcp.stage"] == "source"
  assert events[-1]["inkcre.mcp.error_code"] == "unavailable"
  assert events[-1]["inkcre.mcp.error_count"] == 2
  assert [row["error"]["code"] for row in failed_sources["source_results"]] == [
    "unavailable",
    "unavailable",
  ]
  combined = await query(
    source_scopes=[scope, {"block": -1}],
  )
  assert combined["results"]
  assert events[-1]["outcome"] == "partial"
  assert events[-1]["inkcre.mcp.source_count"] == 2
  assert events[-1]["inkcre.mcp.error_code"] == "not_found"
  assert combined["source_results"][0] == native["result"]
  assert combined["source_results"][1]["error"]["code"] == "not_found"
  local = await query()
  assert "source_results" not in local
  return scope


async def _check_programs(client, call, http, tools):
  script = "21 * 2"
  executed = await call("run_retrieval_program", script=script)
  assert executed["value"] == 42
  continued = await call(
    "run_retrieval_program", script="6 * 7", session=executed["session"]
  )
  assert continued["session"] == executed["session"]
  assert continued["value"] == 42
  response = await http.post("/retrieval/programs", json={"script": script})
  assert response.status_code == 200
  assert response.json()["value"] == executed["value"]
  help_response = await http.get("/retrieval/programs/help")
  assert help_response.status_code == 200
  assert help_response.text in (tools["run_retrieval_program"].description or "")
  invalid = "for item in lexical('q'):\n  pass"
  response = await http.post("/retrieval/programs", json={"script": invalid})
  assert response.status_code == 422
  assert response.json()["kind"] == "preflight"
  assert response.json()["line"] == 1
  bad_script = await client.call_tool("run_retrieval_program", {"script": invalid})
  assert bad_script.is_error
  assert bad_script.structured_content == response.json()


async def _check_invalid_queries(client, events, and_filter, scope, labels):
  cursor = await _check_ranked_pages(partial(_call, client))
  lexical = {"query": NEEDLE, "features": ["lexical"]}
  hybrid = {"query": NEEDLE, "features": ["lexical", "semantic"], "cursor": cursor}
  for arguments in (
    {},
    {**lexical, "cursor": cursor},
    {**hybrid, "query": "different"},
    {**hybrid, "filters": and_filter},
    {**lexical, "cursor": "bogus"},
    {**lexical, "evidence_for": 1, "filters": and_filter},
    {"query": NEEDLE, "features": ["semantic"], "evidence_for": 1},
    {**lexical, "cursor": "bad", "include_info_base": False, "source_scopes": [scope]},
    {"filters": {}},
    {"filters": and_filter, "features": []},
    {"query": NEEDLE},
    {"query": NEEDLE, "features": []},
    {**lexical, "limit": 101},
    {"query": NEEDLE, "features": '["lexical"]'},
    {**lexical, "modes": ["lexical"]},
    {**lexical, "source_scopes": [scope] * 5},
    {**lexical, "source_scopes": [{**scope, "extra": True}]},
    {**lexical, "include_info_base": "false"},
    {"query": "   ", "filters": and_filter},
    {**lexical, "labels_only": True},
    {"filters": and_filter, "cursor": labels["next_cursor"]},
    {"filters": and_filter, "cursor": None},
    {"filters": {"storage": {"eq": True}}},
    {"filters": {"storage": {"eq": "-1"}}},
    {"filters": {"storage": {"eq": None}}},
    {"filters": {"storage": {"eq": 2**31}}},
    {"filters": {"resolver": {"ne": "core.text.v1"}}},
    {"filters": {"content": {"eq": "secret"}}},
  ):
    response = await client.call_tool("query", arguments)
    assert response.is_error and response.structured_content is not None
    assert response.structured_content["error"]["code"] == "invalid_arguments"
    assert events[-1]["outcome"] == "error"
    assert events[-1]["inkcre.mcp.stage"] == "validation"
    assert events[-1]["inkcre.mcp.error_code"] == "invalid_arguments"
    assert NEEDLE not in str(events[-1])
    if arguments == {"query": NEEDLE}:
      assert events[-1]["reason"] == "missing_features"
    if "modes" in arguments:
      assert events[-1]["reason"] == "invalid_modes"

  with patch(
    "app.business.sink.mcp.BlockService.query_blocks",
    side_effect=ValueError("database failure details"),
  ):
    response = await client.call_tool("query", {"filters": and_filter})
  assert response.is_error
  assert response.structured_content is None
  assert events[-1]["inkcre.mcp.error_code"] == "unexpected"
  assert "database failure details" not in str(events[-1])
  assert response.content[0].model_dump()["text"] == "Error executing tool query"
  for collection in ("sources", "blocks"):
    assert (await client.call_tool("meta_discover", {"collection": collection})).is_error


async def _check_expansion(call, events, mapping):
  await submit_graph(
    GraphForm(
      relations=(
        GraphRelationForm(
          from_block_id=mapping[-3], to_block_id=mapping[-5], content="also"
        ),
      )
    )
  )
  focal = f"block:{mapping[-3]}"
  expanded = await call("expand_entities", entities=[focal], context_limit=1)
  first = expanded["results"][0]
  also = first["graph"]["relations"][0]
  assert also["content"] == "also"
  assert events[-1]["inkcre.mcp.next_page_count"] == 1
  cursors = {focal: first["next_cursor"]}
  refs = [
    focal,
    f"relation:{also['id']}",
    "block:2147483648",
    f"block:{mapping[-5]}",
    focal,
  ]
  tail = await call("expand_entities", entities=refs, cursors=cursors)
  assert [row["entity"] for row in tail["results"]] == refs
  last, edge, invalid, other, repeated = tail["results"]
  assert last == repeated
  assert edge["graph"]["relations"] == other["graph"]["relations"] == [also]
  assert invalid["error"]["code"] == "invalid_arguments"
  assert [r["content"] for r in last["graph"]["relations"]] == ["supports"]
  assert last["next_cursor"] is None
  mismatch = await call(
    "expand_entities", entities=[focal], direction="out", cursors=cursors
  )
  assert mismatch["results"][0]["error"]["code"] == "invalid_arguments"

  scoped = await call("expand_entities", entities=[focal], contents=["supports"])
  assert [r["content"] for r in scoped["results"][0]["graph"]["relations"]] == ["supports"]
  mismatch = await call(
    "expand_entities", entities=[focal], contents=["also"], cursors=cursors
  )
  assert mismatch["results"][0]["error"]["code"] == "invalid_arguments"
  path = {
    "from_block": mapping[-3],
    "to_block": mapping[-5],
    "contents": ["also"],
  }
  for limit, status in ((1, "limit_reached"), (2000, "found")):
    result = await call("find_path", **path, max_explored_blocks=limit)
    assert result["status"] == status


async def _check_http_routes(http, filters_to_check, target_ids):
  for path, limit_options in (
    ("/lexical-retrieval", {"limit": 2}),
    ("/retrieval/lexical", {"limit": 2}),
    ("/semantic-retrieval", {"options": {"limit": 2}}),
    ("/retrieval/semantic", {"options": {"limit": 2}}),
  ):
    args = {"query": NEEDLE, **limit_options}
    page = await http.post(path, json=args)
    assert page.status_code == 200
    token = page.json()["next_cursor"]
    assert token
    more = await http.post(path, json={**args, "cursor": token})
    assert more.status_code == 200
    assert more.json()["matches"] != page.json()["matches"]
    bad = await http.post(path, json={**args, "query": "different", "cursor": token})
    assert bad.status_code == 422
  for filters in filters_to_check:
    typed = BlockQueryFilters.model_validate(filters)
    lexical_request = LexicalRetrievalRequest(query=NEEDLE, limit=2, filters=typed)
    semantic_request = SemanticRetrievalRequest(
      query=NEEDLE, options=VectorRetrievalOptions(limit=2, filters=typed)
    )
    for mode, request, key in (
      ("lexical", lexical_request, "block"),
      ("semantic", semantic_request, "entity"),
    ):
      for path in (f"/retrieval/{mode}", f"/{mode}-retrieval"):
        response = await http.post(path, json=request.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        assert {row[key]["id"] for row in response.json()["matches"]} == target_ids


@dataclass(frozen=True)
class _Corpus:
  storage: int
  contents: list[str]
  mapping: dict[int, int]
  unindexed: int

  @property
  def targets(self) -> set[int]:
    return {self.mapping[-1], self.mapping[-2]}


async def _seed_corpus() -> _Corpus:
  storages = await StorageManager.discover_instances(limit=100)
  storage_id = next(row["id"] for row in storages if row["type"] == "postgresql_binary")
  assert storage_id < 0
  storage = await StorageManager.get_storage_async(storage_id)
  assert isinstance(storage, WritableStorage)
  contents = [f"Target evidence {i} " + "context " * 40 + NEEDLE for i in range(2)]
  async with graph_uow() as uow:
    pointers = [
      await storage.create_content(text.encode(), uow.storage) for text in contents
    ]
  targets = [
    GraphBlockForm(id=-(i + 1), resolver="core.text.v1", storage=storage_id, content=ptr)
    for i, ptr in enumerate(pointers)
  ]
  distractors = [
    GraphBlockForm(
      id=-(i + 3), resolver="test.distractor.v1", content=f"{NEEDLE} distractor {i}"
    )
    for i in range(5)
  ]
  graph = GraphForm(
    blocks=(
      *targets,
      *distractors,
      GraphBlockForm(id=-8, resolver="legacy/unloaded", content="historical evidence"),
      GraphBlockForm(id=-9, resolver="core.text.v1", content="Other storage"),
      GraphBlockForm(
        id=-10, resolver="test.distractor.v1", storage=storage_id, content=pointers[0]
      ),
    ),
    relations=(GraphRelationForm(from_block_id=-3, to_block_id=-4, content="supports"),),
  )
  mapping = {row.local_id: row.id for row in (await submit_graph(graph)).blocks}
  lexical = await LexicalRetrievalManager.maintain()
  semantic = await SemanticRetrievalManager.maintain()
  assert lexical.indexed == 9 and semantic.embedded == 10
  async with graph_uow() as uow:
    unindexed_pointer = await storage.create_content(UNINDEXED_NEEDLE.encode(), uow.storage)
  pending = GraphBlockForm(
    id=-1, resolver="core.text.v1", storage=storage_id, content=unindexed_pointer
  )
  created = await submit_graph(GraphForm(blocks=(pending,)))
  return _Corpus(storage_id, contents, mapping, created.blocks[0].id)


@asynccontextmanager
async def _mounted_sink(core, caplog):
  from app.middleware import LoggingMiddleware

  @asynccontextmanager
  async def lifespan(app):
    with core.bind():
      await SinkManager.startup(app, core.options.peer_id)
      try:
        yield
      finally:
        await SinkManager.shutdown()

  app = fastapi.FastAPI(lifespan=lifespan)
  app.add_middleware(LoggingMiddleware)
  app.add_middleware(CoreMiddleware, core=core)
  app.include_router(retrieval.ROUTER)
  config = uvicorn.Config(app, log_level="error", lifespan="on")
  transport_logger = logging.getLogger("uvicorn.error")
  transport_logger.addHandler(caplog.handler)
  try:
    async with (
      serve(config) as base,
      httpx.AsyncClient(base_url=base, trust_env=False) as http,
    ):
      yield http
  finally:
    transport_logger.removeHandler(caplog.handler)
    await SinkManager.shutdown()


async def _check_discovery(client, events, resources, discoveries):
  tools = {tool.name: tool for tool in (await client.list_tools()).tools}
  assert set(tools) == TOOLS
  assert "features" in tools["query"].input_schema["properties"]
  assert "modes" not in tools["query"].input_schema["properties"]
  assert "class Query:" in (tools["run_retrieval_program"].description or "")
  for name in ("query", "run_retrieval_program"):
    assert tools[name].input_schema["additionalProperties"] is False
    annotations = tools[name].annotations
    assert annotations is not None and annotations.read_only_hint is True
    assert annotations.open_world_hint is True
    assert annotations.destructive_hint is False
  assert discoveries[-1]["inkcre.mcp.result_count"] == len(tools)
  rejected = await client.call_tool("read_blocks", {"blocks": "sensitive-string"})
  assert rejected.is_error
  assert events[-1]["reason"] == "invalid_blocks"
  assert "sensitive-string" not in str(events[-1])
  skill = await client.read_resource(SKILL_URI)
  assert resources[-1]["outcome"] == "success"
  assert SKILL_URI not in str(resources)
  (resource,) = skill.contents
  content = resource.model_dump()["text"]
  assert all(
    token in content for token in ("run_retrieval_program", "features", "retrieval.pyi")
  )
  return tools


async def _check_system_resources(client, events, peer: _Peer, sink_id, local_source_id):
  read = partial(_call, client, "system_resources")
  sources = await read(collection="sources")
  assert [row["id"] for row in sources["results"]] == [peer.source_id, local_source_id]
  (telegram,) = (await read(collection="sources", id=str(peer.source_id)))["results"]
  assert telegram["config"] == {"bound_user_id": 17}
  assert telegram["state"] == {"bot_id": 91, "last_update_id": 200}
  assert telegram["registered_locally"] is False
  for field in ("id", "cursor"):
    invalid = await client.call_tool(
      "system_resources", {"collection": "sources", field: str(2**31)}
    )
    assert invalid.is_error and events[-1]["reason"] == "invalid_selector"
  filters = {"source": peer.source_id, "status": "finished"}
  jobs = partial(read, collection="jobs", limit=1, job_filters=filters)
  first_page = await jobs()
  (first_job,) = first_page["results"]
  assert first_job["id"] == peer.collection_ids[1]
  assert first_job["state"] == {
    "counts": {"saved": 0, "failed": 0},
    "diagnostics": [{"update_id": 200, "scope": "acknowledgement"}],
  }
  second_page = await jobs(cursor=first_page["next_cursor"])
  assert [row["id"] for row in second_page["results"]] == [peer.collection_ids[0]]
  assert second_page["next_cursor"] is None
  sinks = await read(collection="sinks", id=str(sink_id))
  assert sinks["results"][0]["running_locally"]
  extensions = await read(collection="extensions", limit=1)
  assert extensions["results"] == [
    {
      "id": "test/telegram",
      "nickname": "Telegram fixture",
      "local_selection": {
        "peer_id": str(peer.id),
        "distribution": "python",
        "version": "1.0.0",
        "enabled": True,
      },
      "running_version_locally": None,
    }
  ]
  assert extensions["next_cursor"] == "test/telegram"
  page = await read(collection="extensions", cursor=extensions["next_cursor"])
  assert page["next_cursor"] is None
  (unselected,) = page["results"]
  assert unselected["id"] == "test/unselected"
  assert unselected["local_selection"] is None
  assert page == await read(collection="extensions", id="test/unselected")
  for value in (sources, telegram, first_page, second_page, sinks, extensions):
    serialized = json.dumps(value)
    assert all(secret not in serialized for secret in (peer.source_secret, peer.pat))
  for collection in (
    "crons",
    "peers",
    "extensions",
    "agents",
    "ai_models",
    "embedding_profiles",
  ):
    assert "results" in await read(collection=collection)
  status = await _call(client, "lexical_index_status")
  assert status["has_missing_or_stale_projection"] is True
  assert status["coverage"]["missing"] and not status["coverage"]["stale"]
  assert 0 < status["coverage"]["missing_count"] < status["coverage"]["total"]
  assert status["maintain"]["job_type_installed"] is True
  assert status["maintain"]["latest"] is None


async def _all_rows(call, tool, **arguments):
  seen = set()
  rows = []
  while True:
    page = await call(tool, limit=1, **arguments)
    rows.extend(page["results"])
    cursor = page["next_cursor"]
    if cursor is None:
      return rows
    assert cursor not in seen, (tool, cursor)
    seen.add(cursor)
    arguments["cursor"] = cursor


async def _discover_storage(call):
  catalogs = {
    name: await _all_rows(call, "meta_discover", collection=name, cursor=None)
    for name in ("resolvers", "source_types", "storage_types", "storages")
  }
  resolvers = {row["id"] for row in catalogs["resolvers"]}
  assert "core.text.v1" in resolvers and "legacy/unloaded" not in resolvers
  assert catalogs["source_types"] and catalogs["storage_types"]
  return next(
    row["id"] for row in catalogs["storages"] if row["type"] == "postgresql_binary"
  )


async def _check_coverage(call, events, trace_ids, sink_id, and_filter):
  query = partial(call, "query", query=UNINDEXED_NEEDLE, features=["lexical"])
  missing = await query(filters=and_filter)
  event = events[-1]
  assert event.keys() <= _METADATA
  assert event["inkcre.tool.id"] == "query"
  assert trace_ids[-1] is not None
  query_trace = trace_ids[-1]
  assert event["inkcre.request.id"] == query_trace
  query_duration = event["duration_ms"]
  assert event["inkcre.sink.id"] == sink_id
  assert event["inkcre.retrieval.method"] == "lexical"
  assert event["inkcre.mcp.total"] == 3
  assert event["inkcre.mcp.missing_count"] == 1
  assert event["inkcre.mcp.stale_count"] == event["inkcre.mcp.result_count"] == 0
  assert event["duration_ms"] >= 0 and event["outcome"] == "success"
  assert UNINDEXED_NEEDLE not in str(event)
  assert missing == {
    "next_cursor": None,
    "results": [],
    "errors": [],
    "lexical_index_coverage": {
      "missing": True,
      "stale": False,
      "total": 3,
      "missing_count": 1,
      "stale_count": 0,
    },
  }
  covered = await query(filters={"resolver": {"eq": "test.distractor.v1"}})
  assert covered["results"] == []
  assert covered["lexical_index_coverage"] == {
    "missing": False,
    "stale": False,
    "total": 6,
    "missing_count": 0,
    "stale_count": 0,
  }
  return query_trace, query_duration


async def _check_filters(call, events, corpus: _Corpus, conditions, calls):
  mapping = corpus.mapping
  storage_filter, resolver_filter, and_filter = conditions
  expected_condition_ids = corpus.targets | {corpus.unindexed}
  query_labels = partial(call, "query", filters=and_filter, labels_only=True, limit=2)
  labels = await query_labels()
  tail = await query_labels(cursor=labels["next_cursor"])
  assert events[-1]["inkcre.retrieval.method"] == "labels"
  assert tail["next_cursor"] is None
  page_rows = labels["results"] + tail["results"]
  assert [row["id"] for row in page_rows] == sorted(expected_condition_ids)
  assert all(set(row) == {"id", "label"} for row in page_rows)
  assert {row["id"] for row in page_rows if row["label"]} == corpus.targets
  batch = await call(
    "invoke_resolver_methods",
    calls=[{"block": mapping[-9], "method": "get_label"} for _ in range(38)],
  )
  assert len(batch["results"]) == 38
  event = events[-1]
  assert event.keys() <= _METADATA
  assert event["inkcre.tool.id"] == "invoke_resolver_methods"
  assert event["inkcre.mcp.batch_size"] == event["inkcre.mcp.label_count"] == 38
  assert event["inkcre.mcp.result_count"] == 38
  assert event["inkcre.mcp.error_count"] == 0
  assert batch["results"][0]["result"] not in str(event)
  assert (await call("lexical_index_status"))["maintain"]["latest"] is None
  provider_calls = len(calls)
  for filters, expected_ids in (
    (storage_filter, expected_condition_ids | {mapping[-10]}),
    (resolver_filter, expected_condition_ids | {mapping[-9]}),
    (and_filter, expected_condition_ids),
  ):
    rows = await _all_rows(call, "query", filters=filters)
    assert all("score" not in row and "evidence" not in row for row in rows)
    assert [row["id"] for row in rows] == sorted(expected_ids)
    assert len({row["id"] for row in rows}) == len(rows)
  assert len(calls) == provider_calls
  historical = await call("query", filters={"resolver": {"eq": "legacy/unloaded"}})
  assert [row["id"] for row in historical["results"]] == [mapping[-8]]
  return labels


async def _check_prefiltered_ranking(call, profile, corpus: _Corpus, conditions, calls):
  mapping = corpus.mapping
  target_ids = corpus.targets
  refs = [f"block:{identity}" for identity in sorted(target_ids)]
  opened = await call("open_entities", entities=refs)
  assert [row["entity"] for row in opened["results"]] == refs
  read = await call("read_blocks", blocks=sorted(target_ids), content="solved")
  assert {row["content"] for row in read["results"]} == set(corpus.contents)
  query = partial(call, "query", query=NEEDLE, limit=2)
  explicit = await query(features=["semantic"], profile=profile)
  assert explicit["results"] and not explicit["errors"]
  assert explicit["results"][0]["reasons"][0]["profile"] == profile
  distractors = {f"block:{mapping[-i]}" for i in range(3, 8)}
  for mode in ("lexical", "semantic"):
    unfiltered = await query(features=[mode])
    assert unfiltered["errors"] == []
    top = {row["entity"] for row in unfiltered["results"]}
    assert top.isdisjoint(refs)
    wide = await query(features=[mode], limit=6)
    alternatives = {row["entity"]: row for row in wide["results"]}
    assert distractors <= alternatives.keys()
    assert set(refs).isdisjoint(row["entity"] for row in wide["results"][:5])
    if mode == "lexical":
      assert top <= distractors
    else:
      relation = next(
        row for ref, row in alternatives.items() if ref.startswith("relation:")
      )
      assert relation["label"] == f"block:{mapping[-3]} → supports → block:{mapping[-4]}"
      missing = alternatives[f"block:{mapping[-3]}"]
      assert missing["label"] == f"block:{mapping[-3]}"
      assert missing["reasons"][0]["feature"] == "semantic"
      assert "score" in missing["reasons"][0]
      assert "distractor" in alternatives[f"block:{mapping[-4]}"]["label"]
    for filters in conditions:
      result = await query(features=[mode], filters=filters)
      assert result["errors"] == []
      assert {row["entity"] for row in result["results"]} == set(refs)
      assert len(result["results"]) == 2

  hybrid = partial(call, "query", query=NEEDLE, features=["lexical", "semantic"])
  combined = await hybrid(query=f"  {NEEDLE}\n", filters=conditions[-1], limit=2)
  assert calls[-1] == NEEDLE
  assert combined["errors"] == []
  assert {row["entity"] for row in combined["results"]} == set(refs)
  assert len(combined["results"]) == len(refs)
  for row in combined["results"]:
    assert "Target evidence" in row["label"]
    assert {part["feature"] for part in row["reasons"]} == {"lexical", "semantic"}

  page = partial(hybrid, filters=conditions[-1])
  with patch("app.business.sink.mcp.INLINE_BUDGET", 1):
    tiny = await page()
    assert len(tiny["results"]) == 1 and tiny["next_cursor"]
    rest = await page(cursor=tiny["next_cursor"])
    assert not rest["next_cursor"]
    assert tiny["results"] + rest["results"] == combined["results"]

  # A failed feature must not hide the other or charge a second embedding.
  for feature, manager, method, embeddings in (
    ("lexical", LexicalRepository, "target_items", 1),
    ("semantic", SemanticRetrievalManager, "prepare_query", 0),
  ):
    before = len(calls)
    with patch.object(manager, method, side_effect=RuntimeError("unavailable")):
      degraded = await hybrid(limit=2)
    assert [error["feature"] for error in degraded["errors"]] == [feature]
    assert len(degraded["results"]) == 2 and degraded["next_cursor"]
    assert len(calls) == before + embeddings


async def test_mounted_http_metadata_query_read_and_prefiltered_ranking(
  monkeypatch, caplog
):
  events = []
  http_events = {}
  resources = []
  discoveries = []
  trace_ids = []

  def record(name, attributes, **options):
    if name == "mcp.tool":
      events.append(dict(attributes))
      trace_ids.append(TRACE_ID.get())
    elif name == "mcp.discovery":
      discoveries.append(dict(attributes))
    elif name == "mcp.resource":
      resources.append(dict(attributes))
    elif name == "http.server":
      http_events[TRACE_ID.get()] = dict(attributes)

  monkeypatch.setattr("app.middleware.is_enabled", lambda: True)
  monkeypatch.setattr("inkcre_core.libs.obsrv.telemetry.record_event", record)
  monkeypatch.setattr(SinkManager, "_running", {})
  monkeypatch.setattr(SinkManager, "_locks", {})
  monkeypatch.setattr(SinkManager, "_app", None)
  monkeypatch.setattr(SinkManager, "_SINK_CLASSES", {"core.mcp.v1": MCPSink})
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", {})
  monkeypatch.setattr(SourceManager, "_SOURCE_CLASSES", {})
  monkeypatch.setattr(AIManager, "_DIALECTS", {})
  register_core_resolvers()

  unavailable_label: int | None = None

  class DistractorResolver(TextResolver, rso_type="test.distractor.v1"):
    """A highly ranked alternative whose preview can fail after indexing."""

    async def get_label(self, *, refresh: bool = False) -> str:
      if self.block_id == unavailable_label:
        raise RuntimeError("label disappeared after indexing")
      return await super().get_label(refresh=refresh)

  class SlowResolver(TextResolver, rso_type="test.mcp-slow.v1"):
    async def get_label(self, *, refresh: bool = False) -> str:
      await asyncio.Event().wait()
      return await super().get_label(refresh=refresh)

  class Config(pydantic.BaseModel):
    pass

  class RepositorySearch(SourceTextSearchInput):
    organization: str
    cursor: str | None = None

  source_limits = []

  class TestSource(SourceBase[Config], SearchableSource[RepositorySearch]):
    """An independent Source with repository-shaped arguments and locators."""

    async def collect(self, job, config):
      raise AssertionError("Discovery must not collect")

    async def search(self, source, arguments):
      source_limits.append(arguments.limit)
      scope = arguments.organization
      if scope == "unavailable":
        raise RuntimeError("Source provider failure")
      if arguments.query != NEEDLE:
        return SourceSearchPage(scope=scope, hits=())
      if scope == "paged":
        if arguments.cursor is None:
          return SourceSearchPage(scope=scope, hits=(), next_cursor="remaining")
        if arguments.cursor != "remaining":
          raise AssertionError("unexpected cursor")
      return SourceSearchPage(
        scope=scope,
        hits=(SourceSearchHit(label="External repository", locator={"repository": 42}),),
      )

  calls = []

  @AIManager.register_dialect("test.mcp-journey.v1")
  class DeterministicEmbedding(AIDialectAdapter[Config]):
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

  async with mcp_database(read_only=False) as (owner, core):
    peer_id = core.options.peer_id
    await StorageManager.setup_builtin_storages_async()
    await SourceManager.sync_source_types_async()
    await JobManager.sync_job_types()
    peer = _seed_peer(owner, peer_id)
    pat = peer.pat
    await DeploymentConfigService.replace(
      "semantic_retrieval",
      "core.semantic_retrieval.config.v1",
      {"default_profile": peer.profile},
    )
    corpus = await _seed_corpus()
    unavailable_label = corpus.mapping[-3]
    test_source = await SourceManager.create(
      f"{TestSource.__module__}.{TestSource.__qualname__}", nickname="Test repositories"
    )
    async with source_uow() as uow:
      anchor = await SourceManager.ensure_block_async(test_source, uow)

    async with _mounted_sink(core, caplog) as http:
      sink = await SinkManager.create("core.mcp.v1", config={"pat": pat})
      assert sink.id is not None
      sink_id = sink.id
      url = str(http.base_url.join(f"/sinks/{sink_id}/mcp"))
      auth = {"Authorization": f"Bearer {pat}"}
      assert (await http.post(url, headers=auth, json={})).status_code == 404
      await SinkManager.enable(sink_id, peer_id)
      maintenance_request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
          "name": "submit_lexical_maintenance",
          "arguments": {"operation": "maintain"},
        },
      }
      for headers in ({}, {"Authorization": "Bearer wrong"}):
        response = await http.post(url, headers=headers, json=maintenance_request)
        assert response.status_code == 401
      async with connect_mcp(url, pat) as client:
        call = partial(_call, client)
        tools = await _check_discovery(client, events, resources, discoveries)
        await _check_system_resources(client, events, peer, sink_id, test_source.id)
        discovered_storage = await _discover_storage(call)
        scope = await _check_source_search(
          call, events, anchor, corpus.mapping, source_limits
        )
        assert discovered_storage == corpus.storage
        storage_filter = {"storage": {"eq": discovered_storage}}
        resolver_filter = {"resolver": {"eq": "core.text.v1"}}
        and_filter = {**storage_filter, **resolver_filter}
        conditions = (storage_filter, resolver_filter, and_filter)
        query_trace, query_duration = await _check_coverage(
          call, events, trace_ids, sink_id, and_filter
        )
        labels = await _check_filters(call, events, corpus, conditions, calls)
        await _check_programs(client, call, http, tools)
        await _check_prefiltered_ranking(call, peer.profile, corpus, conditions, calls)
        await _check_invalid_queries(client, events, and_filter, scope, labels)
        await _check_expansion(call, events, corpus.mapping)

      await _check_http_routes(http, conditions, corpus.targets)
      async with connect_mcp(url, pat) as client:
        await _check_maintenance(client, owner, events, unavailable_label, corpus.unindexed)

      await SinkManager.disable(sink_id, peer_id)
      assert (await http.post(url, headers=auth, json={})).status_code == 404
      healthy = await http.get(f"/embedding-profiles/{peer.profile}")
      assert healthy.status_code == 200 and healthy.json()["id"] == peer.profile
      await SinkManager.enable(sink_id, peer_id)
      async with connect_mcp(url, pat) as reconnected:
        assert {tool.name for tool in (await reconnected.list_tools()).tools} == TOOLS

      shutdown_start = len(caplog.records)

    assert pat not in str(events)
    request = http_events[query_trace]
    assert request["inkcre.request.id"] == query_trace
    assert len({event["inkcre.request.id"] for event in events}) == len(events)
    assert all(event.keys() <= _METADATA for event in events)
    assert all(
      event["inkcre.request.id"] in http_events
      for event in events + resources + discoveries
    )
    assert request["http.route"] == "/sinks/{sink_id}/mcp"
    assert request["http.response.status_code"] == 200
    assert request["duration_ms"] >= query_duration
    async with httpx.AsyncClient(trust_env=False, timeout=2) as http:
      with pytest.raises(httpx.ConnectError):
        await http.post(url, headers=auth, json={})
    shutdown_errors = [
      record.getMessage()
      for record in caplog.records[shutdown_start:]
      if record.levelno >= logging.ERROR
    ]
    assert not shutdown_errors, shutdown_errors
