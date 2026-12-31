"""Real PostgreSQL proof for lexical projection, freshness, and ranking."""

import asyncio
import datetime
import inspect
from typing import cast

from tests.asgi import router_client
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.persistence.info_base.uow import graph_uow


import pytest
import sqlalchemy
from sqlalchemy import event

from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.cron import CronManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_MAINTAIN_JOB_TYPE,
  LEXICAL_REBUILD_JOB_TYPE,
  LexicalRetrievalManager,
)
from inkcre_core.business.lexical_retrieval import job as lexical_job
from tests.database import (
  TestSession,
  seed_blocks,
  seed_block_id,
  seed_block_ids,
  seed_relation,
)
from inkcre_core.schemas.info_base.block import BlockForm, FileMetadata
from inkcre_core.schemas.cron import CronForm
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import (
  LexicalMaintenanceOptions,
  LexicalProjectionCoverage,
)


pytestmark = [pytest.mark.database, pytest.mark.usefixtures("empty_graph")]


@pytest.fixture(autouse=True)
def resolvers():
  register_core_resolvers()


async def test_original_filename_and_body_find_the_same_block():

  storage = await StorageManager.get_storage_async(-4)
  assert isinstance(storage, WritableStorage)
  async with graph_uow() as uow:
    pointer = await storage.create_content(b"Content about stellar wind", uow.storage)
    original = await uow.blocks.create(
      BlockForm(
        storage=-4,
        resolver="core.text.v1",
        content=FileMetadata(filename=" 观测报表.txt ", media_type="text/plain").wrap(
          pointer
        ),
      )
    )
  assert original.id is not None
  report = await LexicalRetrievalManager.maintain(materialize_missing=False)
  assert report.indexed == 1
  for term in ("观测报表", "stellar wind"):
    result = await LexicalRetrievalManager.retrieve_local(term)
    (hit,) = result.matches
    assert hit.block.id == original.id and hit.label == "观测报表.txt"


async def test_literal_chinese_ranking_freshness_and_cascade():
  phrase, terms_only, chinese, deleted = seed_block_ids(
    [
      "alpha beta is one continuous technical identifier",
      "alpha appears here while unrelated details separate beta",
      "这段材料记录了星间链路故障注入的完整过程",
      "ephemeral deletion clue",
    ]
  )

  report = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=20, scan_page_size=2)
  )
  assert report.indexed == 4
  assert report.failed == report.unavailable == 0

  ranked = await LexicalRetrievalManager.retrieve_local("alpha beta")
  assert [match.block.id for match in ranked.matches[:2]] == [phrase, terms_only]
  assert ranked.matches[0].evidence == "label_substring"
  assert ranked.matches[1].evidence == "terms"

  chinese_result = await LexicalRetrievalManager.retrieve_local("链路故障")
  assert chinese_result.matches[0].block.id == chinese
  assert chinese_result.matches[0].evidence == "label_substring"

  await BlockService.edit_block(phrase, content="replacement clue after authoritative edit")
  assert not (await LexicalRetrievalManager.retrieve_local("continuous technical")).matches
  update = await LexicalRetrievalManager.maintain()
  assert update.indexed == 1
  updated_result = await LexicalRetrievalManager.retrieve_local("replacement clue")
  assert updated_result.matches[0].block.id == phrase

  assert await BlockService.delete(deleted)
  with TestSession() as db:
    remaining = (
      db.connection()
      .execute(
        sqlalchemy.text(
          "SELECT count(*) FROM inkcre.block_lexical_records WHERE block = :block"
        ),
        {"block": deleted},
      )
      .scalar_one()
    )
  assert remaining == 0


async def test_unknown_resolver_is_bounded_unavailable_diagnostic():
  block = seed_block_id(BlockForm(resolver="unknown.lexical.v1", content="opaque"))

  report = await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(max_records=1, diagnostic_limit=1)
  )

  assert report.indexed == report.failed == 0
  assert report.unavailable == 1
  assert report.diagnostics[0].block == block
  assert report.diagnostics[0].reason == "unknown_resolver"


async def test_direct_and_cron_created_jobs_share_exact_handler_path(
  job_execution,
):
  seed_block_id("scheduled lexical maintenance clue")

  direct = await JobManager.create(
    LEXICAL_MAINTAIN_JOB_TYPE,
    {"options": {"max_records": 10, "scan_page_size": 10}},
  )
  assert direct.id is not None
  assert await JobManager.run(direct.id)
  with TestSession() as db:
    persisted = db.get(JobModel, direct.id)
    assert persisted is not None
    assert persisted.status == JobStatus.FINISHED
    assert persisted.state["indexed"] == 1

  form = CronForm(
    schedule="* * * * *",
    job_type=LEXICAL_REBUILD_JOB_TYPE,
    job_parameters={"options": {"max_records": 10}},
  )
  cron = await CronManager.create(form)
  assert cron.id is not None
  assert await CronManager.check() == 1
  cron = await CronManager.get(cron.id)
  assert cron and cron.id is not None and cron.last_job is not None
  scheduled = await CronManager.run_now(cron.id)
  repeated = await CronManager.run_now(cron.id)
  assert repeated.id != scheduled.id
  rebound = await CronManager.update(cron.id, form.model_copy(update={"enabled": False}))
  assert not rebound.enabled
  assert scheduled.type == LEXICAL_REBUILD_JOB_TYPE
  assert scheduled.id is not None
  assert await JobManager.run(scheduled.id)
  with TestSession() as db:
    persisted = db.get(JobModel, scheduled.id)
    assert persisted is not None
    assert persisted.status == JobStatus.FINISHED
    assert persisted.state["indexed"] == 1


async def _finish_automatic_batch(job_id: int) -> JobModel:
  async with asyncio.timeout(10):
    while True:
      job = await JobManager.get(job_id)
      assert job is not None
      if job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
        assert job.status == JobStatus.FINISHED, job.state
        return job
      await asyncio.sleep(0.01)


async def test_automatic_sweep_resumes_past_unavailable_blocks_and_wraps(
  job_execution,
):
  unavailable = seed_block_ids(
    [BlockForm(resolver="unknown.lexical.v1", content="not indexable")] * 101
  )
  first_unavailable = unavailable[0]

  block = await BlockService.create(
    BlockForm(resolver="core.text.v1", content="ordinary lexical sweep example")
  )
  assert not (await LexicalRetrievalManager.retrieve_local("ordinary lexical")).matches
  assert (await LexicalRetrievalManager.projection_coverage()).missing
  pending = [
    job
    for job in await asyncio.gather(
      lexical_job.schedule_automatic_lexical_maintenance(),
      lexical_job.schedule_automatic_lexical_maintenance(),
    )
    if job is not None
  ]
  assert len(pending) == 1 and pending[0].id is not None
  first = await _finish_automatic_batch(pending[0].id)
  assert first.state["unavailable"] == 100
  assert first.state["next_after_block"] == unavailable[99]

  followup = await lexical_job.schedule_automatic_lexical_maintenance()
  assert followup is not None and followup.id is not None
  finished = await _finish_automatic_batch(followup.id)
  assert finished.state["next_after_block"] is None
  assert finished.state["indexed"] == finished.state["unavailable"] == 1
  assert await lexical_job.schedule_automatic_lexical_maintenance() is None
  indexed = await LexicalRetrievalManager.retrieve_local("ordinary lexical sweep")
  assert [match.block.id for match in indexed.matches] == [block.id]

  assert block.id is not None
  await BlockService.edit_block(block.id, content="edited ordinary lexical response")
  await BlockService.edit_block(
    first_unavailable, resolver="core.text.v1", content="recoverable lexical text"
  )
  assert await LexicalRetrievalManager.projection_coverage() == (
    LexicalProjectionCoverage(total=102, missing_count=101, stale_count=1)
  )
  restarted = await lexical_job.schedule_automatic_lexical_maintenance()
  assert restarted is not None and restarted.id is not None
  await _finish_automatic_batch(restarted.id)
  updated = await lexical_job.schedule_automatic_lexical_maintenance()
  assert updated is not None and updated.id is not None
  await _finish_automatic_batch(updated.id)
  assert (await LexicalRetrievalManager.retrieve_local("edited ordinary")).matches
  assert (await LexicalRetrievalManager.retrieve_local("recoverable lexical")).matches
  assert not (await LexicalRetrievalManager.projection_coverage()).stale


async def test_automatic_retry_only_defers_unchanged_http_denials(
  job_execution, monkeypatch
):
  from aiohttp import ClientResponseError, RequestInfo
  from inkcre_core.schemas.info_base.query import BlockQueryFilters

  blocked = seed_block_id("initial projection")
  status = 403
  project = LexicalRetrievalManager._project

  async def project_with_denial(block):
    if block.id == blocked:
      raise ClientResponseError(cast(RequestInfo, None), (), status=status)
    return await project(block)

  monkeypatch.setattr(
    LexicalRetrievalManager, "_project", staticmethod(project_with_denial)
  )
  monkeypatch.setattr(lexical_job, "_SWEEP_RETRY_DELAY", datetime.timedelta())

  async def sweep():
    scheduled = await lexical_job.schedule_automatic_lexical_maintenance()
    assert scheduled is not None and scheduled.id is not None
    return (await _finish_automatic_batch(scheduled.id)).state

  assert (await sweep())["diagnostics"] == [
    {"block": blocked, "outcome": "failed", "reason": "http_403"}
  ]
  assert await lexical_job.schedule_automatic_lexical_maintenance() is None
  fresh = await BlockService.create(
    BlockForm(resolver="core.text.v1", content="fresh item")
  )
  assert (await sweep())["indexed"] == 1
  assert await lexical_job.schedule_automatic_lexical_maintenance() is None
  await BlockService.edit_block(blocked, content="edited origin")
  assert (await sweep())["failed"] == 1
  assert await lexical_job.schedule_automatic_lexical_maintenance() is None
  with monkeypatch.context() as patch:
    patch.setattr(lexical_job, "_EXTERNAL_RETRY_DELAY", datetime.timedelta())
    status = 503
    assert (await sweep())["diagnostics"][0]["reason"] == "http_503"
  assert (await sweep())["failed"] == 1

  assert fresh.id is not None
  await BlockService.edit_block(fresh.id, content="new name")
  filters = BlockQueryFilters.model_validate({"resolver": {"eq": "core.text.v1"}})
  assert await LexicalRetrievalManager.label_page(filters, limit=10, after=None) == [
    {"id": blocked, "label": None},
    {"id": fresh.id, "label": None},
  ]


async def test_obsolete_projection_does_not_overwrite_concurrent_edit(monkeypatch):
  block_id = seed_block_id("old contents during projection")
  project = LexicalRetrievalManager._project

  async def project_while_editing(block):
    projection = await project(block)
    await BlockService.edit_block(block_id, content="current lexical contents")
    return projection

  with monkeypatch.context() as patch:
    patch.setattr(LexicalRetrievalManager, "_project", staticmethod(project_while_editing))
    report = await LexicalRetrievalManager.maintain()
  assert report.indexed == 0 and report.deferred == 1
  assert not (await LexicalRetrievalManager.retrieve_local("old contents")).matches
  assert (await LexicalRetrievalManager.maintain()).indexed == 1
  assert (await LexicalRetrievalManager.retrieve_local("current lexical contents")).matches


async def test_bounded_rebuild_reuses_cutoff_and_finishes_at_exact_limit():
  first, second = seed_block_ids(("first existing", "second existing"))
  assert (await LexicalRetrievalManager.maintain()).indexed == 2
  options = LexicalMaintenanceOptions(max_records=1)
  first_batch = await LexicalRetrievalManager.rebuild(options)
  assert first_batch.next_after_block == first
  assert first_batch.rebuild_cutoff is not None
  seed_block_id("created after cutoff")
  second_batch = await LexicalRetrievalManager.rebuild(
    options.model_copy(
      update={
        "after_block": first,
        "rebuild_cutoff": first_batch.rebuild_cutoff,
      }
    )
  )
  assert second > first
  assert second_batch.indexed == 1 and second_batch.next_after_block is None
  assert second_batch.rebuild_cutoff == first_batch.rebuild_cutoff
  assert not (await LexicalRetrievalManager.retrieve_local("created after cutoff")).matches


async def test_targets_rank_before_limit_keep_evidence_and_follow_the_current_graph():
  from extensions.mail.resolver import EmailResolver
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.schemas.info_base.query import BlockQueryFilters
  from sqlmodel import col
  from inkcre_core.schemas.info_base.relation import RelationModel

  ResolverManager.register_resolver(EmailResolver)

  async def search(query, limit=20, **filters):
    return (await LexicalRetrievalManager.retrieve_targets(query, limit, **filters)).groups

  with TestSession.begin() as db:
    email, html, plain, attachment, body, original = seed_block_ids(
      [
        BlockForm(resolver=EmailResolver.__rsotype__, content='{"subject":"One message"}'),
        BlockForm(resolver="core.html.v1", content="<p>sharedneedle richonly</p>"),
        "first line\nsharedneedle",
        BlockForm(resolver="core.html.v1", content="<p>sharedneedle</p>"),
        BlockForm(resolver="core.html.v1", content="<p>webneedle</p>"),
        BlockForm(resolver="core.html.v1", content="<p>webneedle asideonly</p>"),
      ],
      db,
    )
    seed_relation(
      email, html, '{"role":"body","part_id":"2","alternative_groups":["1"]}', db
    )
    seed_relation(
      email, plain, '{"role":"body","part_id":"1","alternative_groups":["1"]}', db
    )
    seed_relation(email, attachment, '{"role":"attachment","part_id":"3"}', db)
    seed_relation(email, attachment, "not json", db)
    edge = seed_relation(body, original, "core.representation.original", db)
  assert (await LexicalRetrievalManager.rebuild()).indexed == 6
  groups = await search("sharedneedle", 2)
  assert {g.block.id for g in groups} == {email, attachment}
  message = next(g for g in groups if g.block.id == email)
  assert [m.block.id for m in message.matches] == [plain, html]
  assert "One message" in message.label
  assert (await search("richonly"))[0].matches[0].block.id == html
  filters = BlockQueryFilters.model_validate({"resolver": {"eq": "core.html.v1"}})
  assert {g.block.id for g in await search("sharedneedle", filters=filters)} == {
    html,
    attachment,
  }
  assert len((await LexicalRetrievalManager.retrieve_local("sharedneedle")).matches) == 3
  assert len((await search("webneedle"))) == 1
  assert (await search("asideonly"))[0].block.id == body
  # No projection updates are required to remove a claim or resolve ambiguity.
  seed_relation(attachment, original, "core.representation.original")
  assert (await search("asideonly"))[0].block.id == original
  with TestSession.begin() as session:
    session.connection().execute(
      sqlalchemy.delete(RelationModel).where(col(RelationModel.to_block_id) == original)
    )
  assert edge.id is not None
  assert len((await search("webneedle"))) == 2
  await BlockService.edit_block(plain, content="revised")
  assert (await search("sharedneedle"))[0].matches[0].block.id == html
  await LexicalRetrievalManager.maintain()
  assert (await search("revised"))[0].block.id == email
  await BlockService.delete(plain)
  assert (await search("richonly"))[0].block.id == email
  assert not await search("revised")


@pytest.mark.parametrize(
  "custom_parts", [False, True], ids=["common", "registered-resolver"]
)
async def test_lexical_target_evidence_is_bounded_in_sql(
  monkeypatch, custom_parts, program_sessions
):

  from app.engine import ASYNC_DB_ENGINE
  from app.routes.retrieval import ROUTER
  from inkcre_core.business.retrieval_program import run_retrieval_program
  from inkcre_core.schemas.retrieval_program import RetrievalProgramRequest
  from inkcre_core.business.agent import AgentManager, register_core_agent_tools
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.business.info_base.resolver.text import TextResolver

  register_core_agent_tools()
  owner_kind, relation = "core.text.v1", "core.representation.original"
  if custom_parts:

    class CustomReadingTarget(TextResolver, rso_type="tests.reading-target.v1"):
      lexical_parts = {"core.text.v1": ({"role": "reading-copy"}, 2)}

    owner_kind = "tests.reading-target.v1"
    relation = '{"role":"reading-copy","detail":"extension"}'
    monkeypatch.setitem(ResolverManager.RESOLVER_CLS, owner_kind, CustomReadingTarget)
  with TestSession.begin() as db:
    owner, *parts = seed_block_ids(
      [BlockForm(resolver=owner_kind, content="Reading target")] + ["groupedneedle"] * 24,
      db,
    )
    for part in parts:
      seed_relation(owner, part, relation, db)
  assert (await LexicalRetrievalManager.rebuild()).indexed == 25

  def capture(_connection, cursor, statement, _parameters, _context, _many):
    if statement.lower().startswith("with hit as"):
      reads.append((statement.lower(), cursor.rowcount))

  reads = []
  engine = ASYNC_DB_ENGINE.sync_engine
  (tool,) = AgentManager._bind_tools(("retrieve",))
  request = tool.input_model.model_validate(
    {"query": "groupedneedle", "features": ["lexical"]}
  )

  event.listen(engine, "after_cursor_execute", capture)
  try:
    async with router_client(ROUTER) as client:
      response = await client.post(
        "/retrieval/features", json={"query": "groupedneedle", "features": ["lexical"]}
      )
      assert response.status_code == 200, response.text
      (group,) = response.json()["items"]
      assert {reason["matches_total"] for reason in group["reasons"]} == {24}
      assert [r["evidence"]["entity"] for r in group["reasons"]] == [
        f"block:{part}" for part in parts[:8]
      ]

    response = tool.handler(request)
    assert inspect.isawaitable(response)
    feature = cast(dict, await response)
    (item,) = feature["items"]
    assert item["entity"] == f"block:{owner}"
    assert item["label"] == "text <Reading target>"
    assert item["score"] == 1 / 61
    assert [reason["evidence"]["entity"] for reason in item["reasons"]] == [
      f"block:{part}" for part in parts[:8]
    ]
    assert {reason["summary"] for reason in item["reasons"]} == {"共 24 条，显示 8 条"}

    result = await run_retrieval_program(
      RetrievalProgramRequest(
        script='features(["lexical"], query="groupedneedle", matches_limit=3)'
      )
    )
    program_sessions.add(result.session)
    assert result.items is not None
    (item,) = result.items
    assert item.entity == f"block:{owner}"
    assert len(item.reasons) == 3
    assert {reason.summary for reason in item.reasons if reason.kind == "feature"} == {
      "共 24 条，显示 3 条"
    }
  finally:
    event.remove(engine, "after_cursor_execute", capture)
  assert [rows for _, rows in reads] == [8, 8, 3]
  assert all("join lateral" in sql and "count(" in sql for sql, _ in reads)


async def test_ranked_pages_and_evidence_do_not_lose_equal_scoring_blocks():
  from app.routes.retrieval import ROUTER

  with TestSession.begin() as db:
    owner, *parts = seed_block_ids(["Owner"] + ["manymatches"] * 127, db)
    for part in parts[:70]:
      seed_relation(owner, part, "core.representation.original", db)
  assert (
    await LexicalRetrievalManager.rebuild(LexicalMaintenanceOptions(max_records=150))
  ).indexed == 128

  async def check(path, options, expected):
    async with router_client(ROUTER) as client:
      params = {"query": "manymatches", "features": ["lexical"], "limit": 51, **options}
      ids = []
      while True:
        response = await client.post(path, json=params)
        assert response.status_code == 200, response.text
        page = response.json()
        ids.extend(int(row["entity"].split(":")[1]) for row in page["items"])
        assert len(ids) <= len(expected)
        if not page.get("next_cursor"):
          break
        params.update(cursor=page["next_cursor"], limit=23)
      assert ids == expected
      changed = await client.post(path, json={**params, "query": "other"})
      assert changed.status_code == 422

  targets = "/retrieval/features"
  await check(targets, {}, [owner, *parts[70:]])
  await check(targets, {"evidence_for": owner}, parts[:70])


async def test_feature_evidence_has_references_without_copying_block_content():

  from app.routes.retrieval import ROUTER

  target = seed_block_id("needle in the reading target")
  original = seed_block_id(
    BlockForm(resolver="core.html.v1", content="<p>needle</p>" + " detail" * 2_000)
  )
  seed_relation(target, original, "core.representation.original")
  assert (await LexicalRetrievalManager.rebuild()).indexed == 2

  async with router_client(ROUTER) as client:
    for filters in (None, {"resolver": {"eq": "core.html.v1"}}):
      body: dict[str, object] = {"query": "needle", "features": ["lexical"], "limit": 1}
      if filters:
        body["filters"] = filters
      response = await client.post("/retrieval/features", json=body)
      assert response.status_code == 200, response.text
      (item,) = response.json()["items"]
      assert item["entity"] == f"block:{original if filters else target}"
      expected = [original] if filters else [target, original]
      assert [r["evidence"]["entity"] for r in item["reasons"]] == [
        f"block:{i}" for i in expected
      ]
      assert " detail" * 100 not in response.text
    body = {"query": "needle", "features": ["lexical"], "target": "block"}
    individual = await client.post("/retrieval/features", json=body)
    assert {item["entity"] for item in individual.json()["items"]} == {
      f"block:{target}",
      f"block:{original}",
    }


async def test_lexical_terms_can_be_substrings_of_separate_chinese_words():
  phrase, scattered, _, _, escaped, _ = seed_block_ids(
    [
      "检索 向量",
      "图书检索实验\n相似度也是用向量计算的",
      "只包含图书检索",
      "仅有向量表示",
      r"时间分配 50%_\详细表",
      "时间分配 5099详细表",
    ]
  )
  await LexicalRetrievalManager.maintain()

  async def hits(query):
    return (await LexicalRetrievalManager.retrieve_local(query)).matches

  assert [m.block.id for m in await hits("检索 向量")] == [phrase, scattered]
  assert [m.block.id for m in await hits("向量  检索\t也是")] == [scattered]
  assert [m.block.id for m in await hits(r"时间 50%_\详")] == [escaped]
  assert not await hits("检索 不存在的特征")
  assert (await hits("检索 向量"))[1].evidence == "terms"
  result = await LexicalRetrievalManager.retrieve_targets("向量 检索")
  assert {g.block.id for g in result.groups} == {phrase, scattered}


async def test_filename_survives_a_failed_read_and_content_recovers_automatically(
  monkeypatch,
):
  from unittest.mock import AsyncMock
  from inkcre_core.business.info_base.labels import read_labels
  from inkcre_core.business.info_base.services import RelationService
  from types import SimpleNamespace

  (file,) = seed_blocks(
    [
      BlockForm(
        storage=-4,
        resolver="core.file.v1",
        content=FileMetadata(filename="观测报表.csv", origin="private-origin").wrap(
          "private-pointer"
        ),
      )
    ]
  )
  assert file.id is not None
  companion = seed_block_id("相关记录")
  edge = seed_relation(companion, file.id, "凭据")
  content = AsyncMock(side_effect=TimeoutError)
  storage = SimpleNamespace(get_raw_content=content)
  monkeypatch.setattr(StorageManager, "get_storage_async", AsyncMock(return_value=storage))

  async def automatic():
    return await LexicalRetrievalManager.maintain(materialize_missing=False)

  async def ids(query):
    return [
      m.block.id for m in (await LexicalRetrievalManager.retrieve_local(query)).matches
    ]

  async def coverage():
    return await LexicalRetrievalManager.projection_coverage()

  report = await automatic()
  assert report.failed == report.indexed == 1
  assert report.diagnostics[0].reason == "source_timeout"
  assert (await coverage()).content_pending_count == 1
  assert await ids("观测报表") == [file.id]
  assert not await ids("private")
  assert not await ids("星间链路")
  related = await RelationService.get_text(edge)
  assert related and "观测报表.csv" in related
  content.assert_awaited_once()
  content.side_effect = None
  content.return_value = "主题,描述\n星间链路,中文正文".encode()
  assert (await automatic()).indexed == 1
  assert content.await_count == 2
  assert (await coverage()).content_pending_count == 0
  assert await ids("报表 中文") == [file.id]
  assert await ids("星间链路") == [file.id]
  assert (await automatic()).indexed == 0
  assert content.await_count == 2
  content.side_effect = TimeoutError
  assert (await LexicalRetrievalManager.rebuild()).failed == 1
  assert await ids("星间链路") == [file.id]
  assert (await coverage()).content_pending_count == 0

  # Without file metadata, projected labels must still be version-safe.
  snapshot = file.model_copy(update={"content": "private-pointer"})
  assert await read_labels([snapshot]) == {file.id: "观测报表.csv"}
  snapshot.updated_at += datetime.timedelta(seconds=1)
  assert await read_labels([snapshot]) == {}


async def test_large_vocabulary_keeps_tail_and_adjacent_records_searchable():
  # A PostgreSQL tsvector has a 1 MiB limit even for a document smaller than 1 MiB.
  large = seed_block_id(" ".join(f"word{i}" for i in range(80_000)) + " 档案最后一行")
  small = seed_block_id("另一份短笔记")

  report = await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions())
  assert (report.indexed, report.failed) == (2, 0)
  for query, expected in (("word1 最后一行", large), ("短笔记", small)):
    result = await LexicalRetrievalManager.retrieve_local(query)
    assert [hit.block.id for hit in result.matches] == [expected]
