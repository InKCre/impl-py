"""Real PostgreSQL proof for lexical projection, freshness, and ranking."""

from inkcre_core.business.info_base.services import BlockService
from tests.database import seed_block


import os

import pytest
import sqlalchemy

from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.job import JobManager
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_MAINTAIN_JOB_TYPE,
  LEXICAL_REBUILD_JOB_TYPE,
  LexicalRetrievalManager,
)
from tests.database import TestSession
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.job import JobModel, JobStatus
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions


pytestmark = [
  pytest.mark.usefixtures("isolated_database_runtime"),
  pytest.mark.skipif(
    not os.getenv("INKCRE_TEST_DATABASE_URL"),
    reason="requires an explicitly selected migrated PostgreSQL runtime",
  ),
]


def _text(content: str) -> int:
  block = seed_block(BlockForm(resolver="core.text.v1", content=content))
  assert block.id is not None
  return block.id


def test_literal_ranking_maintenance_diagnostics_freshness_and_cascade(
  async_runner,
):
  register_core_resolvers()
  phrase = _text("alpha beta is one continuous technical identifier")
  terms_only = _text("alpha appears here while unrelated details separate beta")
  deleted = _text("ephemeral deletion clue")
  # German sharp s expands when case-folded; offsets must still address the source.
  multilingual = _text("Straße " * 120 + "QuarzFund " + "记录 " * 120)

  unknown = seed_block(BlockForm(resolver="core.text.v987", content="opaque"))
  seed_block(BlockForm(resolver="core.text.v987", content="another opaque record"))
  report = async_runner.run(
    LexicalRetrievalManager.maintain(
      LexicalMaintenanceOptions(max_records=20, scan_page_size=2, diagnostic_limit=1)
    )
  )
  assert (report.indexed, report.unavailable, report.failed) == (4, 2, 0)
  assert [(item.block, item.outcome, item.reason) for item in report.diagnostics] == [
    (unknown.id, "unavailable", "unknown_resolver")
  ]

  ranked = async_runner.run(LexicalRetrievalManager.retrieve_local("alpha beta"))
  assert [match.block.id for match in ranked.matches[:2]] == [phrase, terms_only]
  assert ranked.matches[0].evidence == "label_substring"
  assert ranked.matches[1].evidence == "terms"

  result = async_runner.run(LexicalRetrievalManager.retrieve_local("quarzfund"))
  assert [(match.block.id, match.evidence) for match in result.matches] == [
    (multilingual, "text_substring")
  ]
  assert "QuarzFund" in result.matches[0].excerpt

  async def indexed_by_job(job_type):
    job = await JobManager.create(job_type, {"options": {"max_records": 10}})
    assert job.id is not None
    assert await JobManager.run(job.id)
    with TestSession() as db:
      persisted = db.get(JobModel, job.id)
      assert persisted is not None
      assert persisted.status == JobStatus.FINISHED
      return persisted.state["indexed"]

  async_runner.run(JobManager.sync_job_types())
  assert async_runner.run(indexed_by_job(LEXICAL_REBUILD_JOB_TYPE)) == 4
  async_runner.run(
    BlockService.edit_block(phrase, content="replacement clue after authoritative edit")
  )
  assert not async_runner.run(
    LexicalRetrievalManager.retrieve_local("continuous technical")
  ).matches
  assert async_runner.run(indexed_by_job(LEXICAL_MAINTAIN_JOB_TYPE)) == 1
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
