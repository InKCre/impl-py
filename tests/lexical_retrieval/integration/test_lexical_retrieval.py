"""Real PostgreSQL proof for lexical projection, freshness, and ranking."""

import asyncio
import datetime
import inspect
from typing import cast

from inkcre_core.business.info_base.services import BlockService
from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.database import seed_block, seed_blocks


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
from tests.database import TestSession
from inkcre_core.schemas.info_base.block import BlockForm, FileMetadata
from inkcre_core.schemas.cron import CronForm
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import (
  LexicalMaintenanceOptions,
  LexicalProjectionCoverage,
)


pytestmark = pytest.mark.database


def _reset() -> None:
  with TestSession() as db:
    db.connection().execute(
      sqlalchemy.text(
        "TRUNCATE TABLE inkcre.block_lexical_records, inkcre.relations, "
        "inkcre.blocks, inkcre.jobs, inkcre.crons CASCADE"
      )
    )
    db.commit()


def _text(content: str) -> int:
  block = seed_block(BlockForm(resolver="core.text.v1", content=content))
  assert block.id is not None
  return block.id


@pytest.mark.parametrize("body", [b"stellar wind", b"stellar\x00wind"])
def test_original_filename_and_body_find_the_same_block(async_runner, body):
  _reset()
  register_core_resolvers()

  neighbor = _text("同批记录")

  async def scenario():
    await StorageManager.setup_builtin_storages_async()
    storage = await StorageManager.get_storage_async(-4)
    assert isinstance(storage, WritableStorage)
    async with graph_uow() as uow:
      pointer = await storage.create_content(body, uow.storage)
      original = await uow.blocks.create(
        BlockForm(
          storage=-4,
          resolver="core.text.v1",
          content=FileMetadata(filename="观测报表.txt", media_type="text/plain").wrap(
            pointer
          ),
        )
      )
    assert original.id is not None
    try:
      report = await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions())
      assert (report.indexed, report.failed) == (2, 0)
      other = await LexicalRetrievalManager.retrieve_local("同批记录")
      assert [hit.block.id for hit in other.matches] == [neighbor]
      assert await storage.get_raw_content(pointer) == body
      for term in ("观测报表", "stellar wind"):
        result = await LexicalRetrievalManager.retrieve_local(term)
        assert [hit.block.id for hit in result.matches] == [original.id]
    finally:
      async with graph_uow() as uow:
        await uow.blocks.delete(original.id)
        await storage.delete_content(pointer, uow.storage)

  async_runner.run(scenario())


def test_literal_chinese_ranking_freshness_and_cascade(
  async_runner,
):
  _reset()
  register_core_resolvers()
  phrase = _text("alpha beta is one continuous technical identifier")
  terms_only = _text("alpha appears here while unrelated details separate beta")
  chinese = _text("这段材料记录了星间链路故障注入的完整过程")
  deleted = _text("ephemeral deletion clue")

  report = async_runner.run(
    LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=20, scan_page_size=2)
    )
  )
  assert report.indexed == 4
  assert report.failed == report.unavailable == 0

  ranked = async_runner.run(LexicalRetrievalManager.retrieve_local("alpha beta"))
  assert [match.block.id for match in ranked.matches[:2]] == [phrase, terms_only]
  assert ranked.matches[0].evidence == "label_substring"
  assert ranked.matches[1].evidence == "terms"

  chinese_result = async_runner.run(LexicalRetrievalManager.retrieve_local("链路故障"))
  assert chinese_result.matches[0].block.id == chinese
  assert chinese_result.matches[0].evidence == "label_substring"

  async_runner.run(
    BlockService.edit_block(phrase, content="replacement clue after authoritative edit")
  )
  assert not async_runner.run(
    LexicalRetrievalManager.retrieve_local("continuous technical")
  ).matches
  update = async_runner.run(LexicalRetrievalManager.maintain())
  assert update.indexed == 1
  updated_result = async_runner.run(
    LexicalRetrievalManager.retrieve_local("replacement clue")
  )
  assert updated_result.matches[0].block.id == phrase

  assert async_runner.run(BlockService.delete(deleted))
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


def test_unknown_resolver_is_bounded_unavailable_diagnostic(
  async_runner,
):
  _reset()
  block = seed_block(BlockForm(resolver="unknown.lexical.v1", content="opaque"))
  assert block.id is not None

  report = async_runner.run(
    LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=1, diagnostic_limit=1)
    )
  )

  assert report.indexed == report.failed == 0
  assert report.unavailable == 1
  assert report.diagnostics[0].block == block.id
  assert report.diagnostics[0].reason == "unknown_resolver"


def test_direct_and_cron_created_jobs_share_exact_handler_path(
  async_runner,
  job_execution,
):
  _reset()
  register_core_resolvers()
  _text("scheduled lexical maintenance clue")
  async_runner.run(JobManager.sync_job_types())

  direct = async_runner.run(
    JobManager.create(
      LEXICAL_MAINTAIN_JOB_TYPE,
      {"options": {"max_records": 10, "scan_page_size": 10}},
    )
  )
  assert direct.id is not None
  assert async_runner.run(JobManager.run(direct.id))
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
  cron = async_runner.run(CronManager.create(form))
  assert cron.id is not None
  assert async_runner.run(CronManager.check()) == 1
  cron = async_runner.run(CronManager.get(cron.id))
  assert cron is not None and cron.last_job is not None
  scheduled = async_runner.run(CronManager.run_now(cron.id))
  repeated = async_runner.run(CronManager.run_now(cron.id))
  assert repeated.id != scheduled.id
  rebound = async_runner.run(
    CronManager.update(cron.id, form.model_copy(update={"enabled": False}))
  )
  assert not rebound.enabled
  assert scheduled.type == LEXICAL_REBUILD_JOB_TYPE
  assert scheduled.id is not None
  assert async_runner.run(JobManager.run(scheduled.id))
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


def test_automatic_sweep_resumes_past_unavailable_blocks_and_wraps(
  async_runner,
  job_execution,
):
  _reset()
  register_core_resolvers()
  with TestSession() as db, db.begin():
    unavailable = seed_blocks(
      [
        BlockForm(resolver="unknown.lexical.v1", content="not indexable")
        for _ in range(101)
      ],
      db,
    )
  first_unavailable = unavailable[0].id
  assert first_unavailable is not None

  async def exercise() -> None:
    await JobManager.sync_job_types()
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
    assert first.state["next_after_block"] == unavailable[99].id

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

  async_runner.run(exercise())


def test_automatic_retry_only_defers_unchanged_http_denials(
  async_runner, job_execution, monkeypatch
):
  from aiohttp import ClientResponseError, RequestInfo
  from inkcre_core.schemas.info_base.query import BlockQueryFilters

  _reset()
  register_core_resolvers()
  blocked = _text("initial projection")
  status = 403
  project = LexicalRetrievalManager._project

  async def project_with_denial(block, *, materialize_missing):
    if block.id == blocked:
      raise ClientResponseError(cast(RequestInfo, None), (), status=status)
    return await project(block, materialize_missing=materialize_missing)

  monkeypatch.setattr(
    LexicalRetrievalManager, "_project", staticmethod(project_with_denial)
  )
  monkeypatch.setattr(lexical_job, "_SWEEP_RETRY_DELAY", datetime.timedelta())

  async def sweep():
    scheduled = await lexical_job.schedule_automatic_lexical_maintenance()
    assert scheduled is not None and scheduled.id is not None
    return (await _finish_automatic_batch(scheduled.id)).state

  async def exercise():
    nonlocal status
    await JobManager.sync_job_types()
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

  async_runner.run(exercise())


def test_obsolete_projection_does_not_overwrite_concurrent_edit(async_runner, monkeypatch):
  _reset()
  register_core_resolvers()
  block_id = _text("old contents during projection")
  project = LexicalRetrievalManager._project

  async def project_while_editing(block, *, materialize_missing):
    projection = await project(block, materialize_missing=materialize_missing)
    await BlockService.edit_block(block_id, content="current lexical contents")
    return projection

  with monkeypatch.context() as patch:
    patch.setattr(LexicalRetrievalManager, "_project", staticmethod(project_while_editing))
    report = async_runner.run(LexicalRetrievalManager.maintain())
  assert report.indexed == 0 and report.deferred == 1
  assert not async_runner.run(
    LexicalRetrievalManager.retrieve_local("old contents")
  ).matches
  assert async_runner.run(LexicalRetrievalManager.maintain()).indexed == 1
  assert async_runner.run(
    LexicalRetrievalManager.retrieve_local("current lexical contents")
  ).matches


def test_bounded_rebuild_reuses_cutoff_and_finishes_at_exact_limit(async_runner):
  _reset()
  register_core_resolvers()
  first, second = _text("first existing"), _text("second existing")
  assert async_runner.run(LexicalRetrievalManager.maintain()).indexed == 2
  options = LexicalMaintenanceOptions(max_records=1)
  first_batch = async_runner.run(LexicalRetrievalManager.rebuild(options))
  assert first_batch.next_after_block == first
  assert first_batch.rebuild_cutoff is not None
  _text("created after cutoff")
  second_batch = async_runner.run(
    LexicalRetrievalManager.rebuild(
      options.model_copy(
        update={
          "after_block": first,
          "rebuild_cutoff": first_batch.rebuild_cutoff,
        }
      )
    )
  )
  assert second > first
  assert second_batch.indexed == 1 and second_batch.next_after_block is None
  assert second_batch.rebuild_cutoff == first_batch.rebuild_cutoff
  assert not async_runner.run(
    LexicalRetrievalManager.retrieve_local("created after cutoff")
  ).matches


def test_targets_rank_before_limit_keep_evidence_and_follow_the_current_graph(async_runner):
  from extensions.mail.resolver import EmailResolver
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.schemas.info_base.query import BlockQueryFilters
  from sqlmodel import col
  from inkcre_core.schemas.info_base.relation import RelationModel
  from tests.database import seed_relation

  _reset()
  register_core_resolvers()
  ResolverManager.register_resolver(EmailResolver)

  def block(kind, content):
    value = seed_block(BlockForm(resolver=kind, content=content))
    assert value.id is not None
    return value.id

  def search(query, limit=20, **filters):
    return async_runner.run(
      LexicalRetrievalManager.retrieve_targets(query, limit, **filters)
    ).groups

  email = block(EmailResolver.__rsotype__, '{"subject":"One message"}')
  html = block("core.html.v1", "<p>sharedneedle richonly</p>")
  plain = _text("first line\nsharedneedle")
  attachment = block("core.html.v1", "<p>sharedneedle</p>")
  seed_relation(email, html, '{"role":"body","part_id":"2","alternative_groups":["1"]}')
  seed_relation(email, plain, '{"role":"body","part_id":"1","alternative_groups":["1"]}')
  seed_relation(email, attachment, '{"role":"attachment","part_id":"3"}')
  seed_relation(email, attachment, "not json")
  body = block("core.html.v1", "<p>webneedle</p>")
  original = block("core.html.v1", "<p>webneedle asideonly</p>")
  edge = seed_relation(body, original, "core.representation.original")
  assert async_runner.run(LexicalRetrievalManager.rebuild()).indexed == 6
  groups = search("sharedneedle", 2)
  assert {g.block.id for g in groups} == {email, attachment}
  message = next(g for g in groups if g.block.id == email)
  assert [m.block.id for m in message.matches] == [plain, html]
  assert "One message" in message.label
  assert search("richonly")[0].matches[0].block.id == html
  filters = BlockQueryFilters.model_validate({"resolver": {"eq": "core.html.v1"}})
  assert {g.block.id for g in search("sharedneedle", filters=filters)} == {html, attachment}
  assert (
    len(async_runner.run(LexicalRetrievalManager.retrieve_local("sharedneedle")).matches)
    == 3
  )
  assert len(search("webneedle")) == 1
  assert search("asideonly")[0].block.id == body
  # No projection updates are required to remove a claim or resolve ambiguity.
  seed_relation(attachment, original, "core.representation.original")
  assert search("asideonly")[0].block.id == original
  with TestSession() as session, session.begin():
    session.connection().execute(
      sqlalchemy.delete(RelationModel).where(col(RelationModel.to_) == original)
    )
  assert edge.id is not None
  assert len(search("webneedle")) == 2
  async_runner.run(BlockService.edit_block(plain, content="revised"))
  assert search("sharedneedle")[0].matches[0].block.id == html
  async_runner.run(LexicalRetrievalManager.maintain())
  assert search("revised")[0].block.id == email
  async_runner.run(BlockService.delete(plain))
  assert search("richonly")[0].block.id == email
  assert not search("revised")


@pytest.mark.parametrize(
  "custom_parts", [False, True], ids=["common", "registered-resolver"]
)
def test_lexical_target_evidence_is_bounded_in_sql(async_runner, monkeypatch, custom_parts):
  import fastapi
  import httpx

  from app.engine import ASYNC_DB_ENGINE
  from app.routes.retrieval import ROUTER
  from inkcre_core.business.retrieval_program import RetrievalPool, run_retrieval_program
  from inkcre_core.schemas.retrieval_program import RetrievalProgramRequest
  from inkcre_core.business.agent import AgentManager, register_core_agent_tools
  from inkcre_core.business.info_base.resolver import ResolverManager
  from inkcre_core.business.info_base.resolver.text import TextResolver
  from tests.database import seed_relation

  _reset()
  register_core_resolvers()
  register_core_agent_tools()
  owner_kind, relation = "core.text.v1", "core.representation.original"
  if custom_parts:

    class CustomReadingTarget(TextResolver, rso_type="tests.reading-target.v1"):
      lexical_parts = {"core.text.v1": ({"role": "reading-copy"}, 2)}

    owner_kind = "tests.reading-target.v1"
    relation = '{"role":"reading-copy","detail":"extension"}'
    monkeypatch.setitem(ResolverManager.RESOLVER_CLS, owner_kind, CustomReadingTarget)
  with TestSession() as db, db.begin():
    owner, *parts = seed_blocks(
      [BlockForm(resolver=owner_kind, content="Reading target")]
      + [BlockForm(resolver="core.text.v1", content="groupedneedle")] * 24,
      db,
    )
    assert owner.id is not None
    for part in parts:
      assert part.id is not None
      seed_relation(owner.id, part.id, relation, db)
  assert async_runner.run(LexicalRetrievalManager.rebuild()).indexed == 25

  def capture(_connection, cursor, statement, _parameters, _context, _many):
    if statement.lower().startswith("with hit as"):
      reads.append((statement.lower(), cursor.rowcount))

  reads = []
  engine = ASYNC_DB_ENGINE.sync_engine
  (tool,) = AgentManager._bind_tools(("retrieve",))
  request = tool.input_model.model_validate(
    {"query": "groupedneedle", "features": ["lexical"]}
  )

  async def retrieve():
    app = fastapi.FastAPI()
    app.include_router(ROUTER)
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
      response = await client.post(
        "/retrieval/features", json={"query": "groupedneedle", "features": ["lexical"]}
      )
      assert response.status_code == 200, response.text
      (group,) = response.json()["items"]
      assert {r["matches_total"] for r in group["reasons"]} == {24}
      assert [r["evidence"]["entity"] for r in group["reasons"]] == [
        f"block:{part.id}" for part in parts[:8]
      ]

    response = tool.handler(request)
    assert inspect.isawaitable(response)
    feature = cast(dict, await response)
    (item,) = feature["items"]
    assert item["entity"] == f"block:{owner.id}"
    assert item["label"] == "text <Reading target>"
    assert item["score"] == 1 / 61
    assert [reason["evidence"]["entity"] for reason in item["reasons"]] == [
      f"block:{part.id}" for part in parts[:8]
    ]
    assert {reason["summary"] for reason in item["reasons"]} == {"共 24 条，显示 8 条"}

    pool = RetrievalPool()
    try:
      result = await run_retrieval_program(
        RetrievalProgramRequest(
          script='features(["lexical"], query="groupedneedle", matches_limit=3)'
        ),
        pool=pool,
      )
    finally:
      await pool.close()
    assert result.items is not None
    (item,) = result.items
    assert item.entity == f"block:{owner.id}"
    assert len(item.reasons) == 3
    assert {reason.summary for reason in item.reasons if reason.kind == "feature"} == {
      "共 24 条，显示 3 条"
    }

  event.listen(engine, "after_cursor_execute", capture)
  try:
    async_runner.run(retrieve())
  finally:
    event.remove(engine, "after_cursor_execute", capture)
  assert [rows for _, rows in reads] == [8, 8, 3]
  assert all("join lateral" in sql and "count(" in sql for sql, _ in reads)


def test_ranked_pages_and_evidence_do_not_lose_equal_scoring_blocks(async_runner):
  import fastapi
  import httpx

  from app.routes.retrieval import ROUTER
  from tests.database import seed_relation

  _reset()
  register_core_resolvers()
  with TestSession() as db, db.begin():
    owner, *parts = seed_blocks(
      [BlockForm(resolver="core.text.v1", content="Owner")]
      + [BlockForm(resolver="core.text.v1", content="manymatches")] * 127,
      db,
    )
    for part in parts[:70]:
      assert owner.id is not None and part.id is not None
      seed_relation(owner.id, part.id, "core.representation.original", db)
  assert (
    async_runner.run(
      LexicalRetrievalManager.rebuild(LexicalMaintenanceOptions(max_records=150))
    ).indexed
    == 128
  )
  app = fastapi.FastAPI()
  app.include_router(ROUTER)

  async def check(path, options, expected):
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
      params = {"query": "manymatches", "limit": 51, "features": ["lexical"], **options}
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

  all_ids = [part.id for part in parts]
  targets = "/retrieval/features"
  async_runner.run(check(targets, {}, [owner.id, *all_ids[70:]]))
  async_runner.run(check(targets, {"evidence_for": owner.id}, all_ids[:70]))


def test_feature_evidence_has_references_without_copying_block_content(async_runner):
  import fastapi
  import httpx

  from app.routes.retrieval import ROUTER
  from tests.database import seed_relation

  _reset()
  register_core_resolvers()
  target = _text("needle in the reading target")
  original = seed_block(
    BlockForm(resolver="core.html.v1", content="<p>needle</p>" + " detail" * 2_000)
  )
  assert original.id is not None
  seed_relation(target, original.id, "core.representation.original")
  assert async_runner.run(LexicalRetrievalManager.rebuild()).indexed == 2

  app = fastapi.FastAPI()
  app.include_router(ROUTER)

  async def compare():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
      for filters in (None, {"resolver": {"eq": "core.html.v1"}}):
        body: dict[str, object] = {"query": "needle", "features": ["lexical"], "limit": 1}
        if filters:
          body["filters"] = filters
        response = await client.post("/retrieval/features", json=body)
        assert response.status_code == 200, response.text
        (item,) = response.json()["items"]
        assert item["entity"] == f"block:{original.id if filters else target}"
        expected = [original.id] if filters else [target, original.id]
        assert [r["evidence"]["entity"] for r in item["reasons"]] == [
          f"block:{i}" for i in expected
        ]
        assert " detail" * 100 not in response.text
      body = {"query": "needle", "features": ["lexical"], "target": "block"}
      individual = await client.post("/retrieval/features", json=body)
      assert {item["entity"] for item in individual.json()["items"]} == {
        f"block:{target}",
        f"block:{original.id}",
      }

  async_runner.run(compare())


def test_lexical_terms_can_be_substrings_of_separate_chinese_words(async_runner):
  _reset()
  register_core_resolvers()
  phrase = _text("检索 向量")
  scattered = _text("图书检索实验\n相似度也是用向量计算的")
  _text("只包含图书检索")
  _text("仅有向量表示")
  escaped = _text(r"时间分配 50%_\详细表")
  _text("时间分配 5099详细表")
  async_runner.run(LexicalRetrievalManager.maintain())

  def hits(query):
    return async_runner.run(LexicalRetrievalManager.retrieve_local(query)).matches

  assert [m.block.id for m in hits("检索 向量")] == [phrase, scattered]
  assert [m.block.id for m in hits("向量  检索\t也是")] == [scattered]
  assert [m.block.id for m in hits(r"时间 50%_\详")] == [escaped]
  assert not hits("检索 不存在的特征")
  assert hits("检索 向量")[1].evidence == "terms"
  result = async_runner.run(LexicalRetrievalManager.retrieve_targets("向量 检索"))
  assert {g.block.id for g in result.groups} == {phrase, scattered}


def test_filename_survives_a_failed_read_and_content_recovers_automatically(
  async_runner, monkeypatch, request
):
  from unittest.mock import AsyncMock
  from inkcre_core.business.info_base.labels import read_labels
  from inkcre_core.business.info_base.services import RelationService
  from types import SimpleNamespace
  from tests.database import seed_relation

  _reset()
  request.addfinalizer(_reset)
  register_core_resolvers()
  async_runner.run(StorageManager.setup_builtin_storages_async())
  file = seed_block(
    BlockForm(
      storage=-4,
      resolver="core.file.v1",
      content=FileMetadata(filename="观测报表.csv", origin="private-origin").wrap(
        "private-pointer"
      ),
    )
  )
  assert file.id is not None
  companion = _text("相关记录")
  edge = seed_relation(companion, file.id, "凭据")
  content = AsyncMock(side_effect=TimeoutError)
  storage = SimpleNamespace(get_raw_content=content)
  monkeypatch.setattr(StorageManager, "get_storage_async", AsyncMock(return_value=storage))

  def automatic():
    return async_runner.run(LexicalRetrievalManager.maintain(materialize_missing=False))

  def ids(query):
    return [
      m.block.id
      for m in async_runner.run(LexicalRetrievalManager.retrieve_local(query)).matches
    ]

  def coverage():
    return async_runner.run(LexicalRetrievalManager.projection_coverage())

  report = automatic()
  assert report.failed == report.indexed == 1
  assert report.diagnostics[0].reason == "source_timeout"
  assert coverage().content_pending_count == 1
  assert ids("观测报表") == [file.id]
  assert not ids("private")
  assert not ids("星间链路")
  assert "观测报表.csv" in async_runner.run(RelationService.get_text(edge))

  def expire():
    with TestSession() as db, db.begin():
      db.connection().execute(
        sqlalchemy.text("""
        UPDATE inkcre.block_lexical_records
        SET updated_at=now()-interval '7 hours',content_pending_at=now()-interval '7 hours'
        WHERE block=:id
      """),
        {"id": file.id},
      )

  # An unrelated write must not force a second read. Each failed retry
  # starts a new cooldown, even after the prior diagnostics have gone away.
  _text("新笔记")
  assert automatic().indexed == 1
  assert automatic().failed == 0
  content.assert_awaited_once()
  expire()
  assert automatic().failed == 1
  assert automatic().failed == 0
  assert content.await_count == 2
  expire()
  content.side_effect = None
  content.return_value = "主题,描述\n星间链路,中文正文".encode()
  assert automatic().indexed == 1
  assert content.await_count == 3
  assert coverage().content_pending_count == 0
  assert ids("报表 中文") == [file.id]
  assert ids("星间链路") == [file.id]
  assert automatic().indexed == 0
  assert content.await_count == 3
  content.side_effect = TimeoutError
  assert async_runner.run(LexicalRetrievalManager.rebuild()).failed == 1
  assert ids("星间链路") == [file.id]
  assert coverage().content_pending_count == 0

  # Without file metadata, projected labels must still be version-safe.
  snapshot = file.model_copy(update={"content": "private-pointer"})
  assert async_runner.run(read_labels([snapshot])) == {file.id: "观测报表.csv"}
  snapshot.updated_at += datetime.timedelta(seconds=1)
  assert async_runner.run(read_labels([snapshot])) == {}


def test_large_vocabulary_keeps_tail_and_adjacent_records_searchable(async_runner, request):
  _reset()
  request.addfinalizer(_reset)
  register_core_resolvers()
  # A PostgreSQL tsvector has a 1 MiB limit even for a document smaller than 1 MiB.
  large = _text(" ".join(f"word{i}" for i in range(80_000)) + " 档案最后一行")
  small = _text("另一份短笔记")

  async def scenario():
    report = await LexicalRetrievalManager.maintain(LexicalMaintenanceOptions())
    assert (report.indexed, report.failed) == (2, 0)
    for query, expected in (("word1 最后一行", large), ("短笔记", small)):
      result = await LexicalRetrievalManager.retrieve_local(query)
      assert [hit.block.id for hit in result.matches] == [expected]

  async_runner.run(scenario())


def test_automatic_storage_pause_and_retry_are_per_version(
  async_runner, monkeypatch, request
):
  from dataclasses import replace
  from unittest.mock import AsyncMock
  from types import SimpleNamespace
  from inkcre_core.context import current_core
  from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow

  _reset()
  request.addfinalizer(_reset)
  register_core_resolvers()
  run = async_runner.run
  run(StorageManager.setup_builtin_storages_async())
  metadata = FileMetadata(filename="version.csv")
  file = seed_block(
    BlockForm(storage=-4, resolver="core.file.v1", content=metadata.wrap("v1"))
  )
  assert file.id is not None
  _text("still indexed")
  content = AsyncMock(side_effect=TimeoutError)
  monkeypatch.setattr(
    StorageManager,
    "get_storage_async",
    AsyncMock(return_value=SimpleNamespace(get_raw_content=content)),
  )
  core = current_core()
  original = core.options
  monkeypatch.setattr(
    core, "options", replace(original, paused_index_storage_ids=frozenset({-4}))
  )

  async def pending():
    async with lexical_read_uow() as repo:
      return await repo.pending_versions(1)

  def automatic():
    return run(LexicalRetrievalManager.maintain(materialize_missing=False))

  assert automatic().indexed == 1
  assert not run(pending())
  content.assert_not_awaited()
  monkeypatch.setattr(core, "options", original)
  assert file.id in run(pending())
  assert automatic().failed == 1
  assert not run(pending())
  run(BlockService.edit_block(file.id, content=metadata.wrap("v2")))
  assert file.id in run(pending())
  assert automatic().failed == 1
  assert not run(pending())
  content.side_effect = None
  content.return_value = b"data,value"
  assert run(LexicalRetrievalManager.maintain()).indexed == 1
  assert content.await_count == 3


def test_slow_automatic_batch_commits_partial_page_and_resumes(async_runner, monkeypatch):
  from inkcre_core.business.lexical_retrieval import main

  _reset()
  register_core_resolvers()
  first = _text("slow original")
  second = _text("next original")
  monkeypatch.setattr(main, "_AUTOMATIC_BATCH_SECONDS", 0)
  run = async_runner.run
  report = run(LexicalRetrievalManager.maintain(materialize_missing=False))
  assert report.indexed == 1
  assert report.next_after_block == first
  assert run(LexicalRetrievalManager.projection_coverage()).missing_count == 1
  resumed = run(
    LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(after_block=first), materialize_missing=False
    )
  )
  assert resumed.indexed == 1
  assert resumed.next_after_block is None
  assert run(LexicalRetrievalManager.retrieve_local("next")).matches[0].block.id == second


def test_failed_files_across_pages_do_not_restart_the_download_sweep(
  async_runner, monkeypatch, request
):
  from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow

  _reset()
  request.addfinalizer(_reset)
  register_core_resolvers()
  run = async_runner.run
  run(StorageManager.setup_builtin_storages_async())
  with TestSession() as db, db.begin():
    seed_blocks(
      [
        BlockForm(
          storage=-4,
          resolver="core.file.v1",
          content=FileMetadata(filename=f"remote-{i}.csv").wrap(str(i)),
        )
        for i in range(128)
      ],
      db,
    )
  attempts = []

  async def timeout(block, *, materialize_missing):
    attempts.append(block.id)
    raise TimeoutError

  monkeypatch.setattr(LexicalRetrievalManager, "_project", staticmethod(timeout))

  async def batch(cursor=0):
    return await LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(after_block=cursor), materialize_missing=False
    )

  async def pending():
    async with lexical_read_uow() as repo:
      return await repo.pending_versions(21)

  first = run(batch())
  assert first.failed == 100 and first.diagnostics_omitted == 80
  assert first.next_after_block is not None
  assert len(run(pending())) == 21
  assert run(batch(first.next_after_block)).failed == 28
  assert not run(pending())
  assert run(batch()).failed == 0
  assert len(attempts) == len(set(attempts)) == 128
  assert run(LexicalRetrievalManager.projection_coverage()).content_pending_count == 128
