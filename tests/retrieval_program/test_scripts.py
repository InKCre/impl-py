from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from inkcre_core.business import retrieval_program as program
from inkcre_core.business.retrieval_program.host import RetrievalHost
from inkcre_core.schemas.retrieval_program import ProgramError, RetrievalProgramRequest


@pytest.mark.parametrize(
  "script,kind,limit",
  [
    ("fetch(lexical('q'))\nfor hit in lexical('q'):\n  pass", "preflight", None),
    ("lexical(123)", "preflight", None),
    ("lexical('q').expand(direction='back')", "preflight", None),
    ("lexical(", "preflight", None),
    ("import requests", "runtime", None),
    ("import no_such_retrieval_module", "runtime", None),
    ("x = 1 / 0\nx", "runtime", None),
    ("{1, 2}", "runtime", None),
    ("while True:\n  pass", "limit", "turn_time"),
    ("list(range(5000000))", "limit", "memory"),
    ("list(range(101))", "limit", "result_count"),
    ("['一' * 2000] * 50", "limit", "output_size"),
    ("'一' * 2\n" + "#一" * 10000, "limit", "script_size"),
  ],
)
def test_invalid_scripts_and_limits(async_runner, monkeypatch, script, kind, limit):
  async def unexpected(*args, **kwargs):
    pytest.fail("Rejected script must not execute a read or save a snapshot")

  monkeypatch.setattr(program.RetrievalHost, "feature", unexpected)
  monkeypatch.setattr(program, "session_uow", unexpected)

  async def run():
    pool = program.RetrievalPool()
    try:
      with pytest.raises(ProgramError) as error:
        await program.run_retrieval_program(
          RetrievalProgramRequest(script=script), pool=pool
        )
      diagnostic = error.value.diagnostic
      assert diagnostic.kind == kind
      assert diagnostic.limit == limit
      if kind == "preflight":
        assert diagnostic.line and diagnostic.column
    finally:
      await pool.close()

  async_runner.run(run())


def test_total_deadline_cancels_host_work(async_runner, monkeypatch):
  import asyncio

  @asynccontextmanager
  async def slow_database():
    await asyncio.sleep(60)
    pytest.fail("Database read outlived the deadline")
    yield

  monkeypatch.setattr(program, "REQUEST_SECONDS", 0.1)
  monkeypatch.setattr(program, "session_uow", slow_database)
  with pytest.raises(ProgramError) as error:
    async_runner.run(
      program.run_retrieval_program(
        RetrievalProgramRequest(script="1", session=UUID(int=1))
      )
    )
  assert error.value.diagnostic.limit == "request_time"


def test_hits_captures_scores_and_reasons_without_rerunning_features(
  async_runner, monkeypatch
):
  calls = []

  async def feature(self, *args):
    calls.append(args)
    return [
      ("block:1", "one", "pdf", "", 0.5, [{"kind": "script", "summary": "original"}]),
      ("block:2", "two", "pdf", "", 0.9, []),
    ]

  class Repository:
    async def save(self, *args):
      return True

  @asynccontextmanager
  async def session_uow():
    yield Repository()

  monkeypatch.setattr(RetrievalHost, "feature", feature)
  monkeypatch.setattr(program, "session_uow", session_uow)

  async def run():
    result = await program.run_retrieval_program(
      RetrievalProgramRequest(
        script=(
          'items = fetch(lexical("test"))\n'
          "snapshot = hits(items + [items[0]])\n"
          'items[0].reasons[0]["summary"] = "changed"\n'
          "fetched = fetch(snapshot)\n"
          "fetched[0].reasons.clear()\n"
          "rows = [(h.entity, h.score, h.reasons) for h in fetch(snapshot)]\n"
          "[len(fetch(hits([]))), rows,\n"
          " fetch(snapshot.top(1))[0].entity]"
        )
      )
    )
    assert result.value == [
      0,
      [
        ["block:1", 0.5, [{"kind": "script", "summary": "original"}]],
        ["block:2", 0.9, []],
      ],
      "block:2",
    ]
    assert len(calls) == 1

    with pytest.raises(ProgramError) as error:
      await program.run_retrieval_program(
        RetrievalProgramRequest(script='hits(fetch(lexical("test")) * 251)')
      )
    assert error.value.diagnostic.limit == "result_count"

  async_runner.run(run())
