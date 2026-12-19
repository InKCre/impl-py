"""Verify retrieval programs against local fixtures and isolated PostgreSQL test data."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import event
import sqlmodel

from app.engine import ASYNC_DB_ENGINE
from inkcre_core.business.retrieval_program import (
  InvalidRetrievalProgram,
  run_retrieval_program,
)
from inkcre_core.business.graph_retrieval.decision import configured_decision_model
from inkcre_core.business.semantic_retrieval import SemanticRetrievalManager
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from tests.database import TestSession, seed_block, seed_blocks, seed_relation

CASES: dict[str, Any] = json.loads(
  Path(__file__).with_name("program_cases.json").read_text()
)


@pytest.fixture(scope="module")
def refs():
  topology = CASES["topology"]
  with TestSession() as session, session.begin():
    blocks = {
      alias: cast(
        int, seed_block(BlockForm(resolver="core.text.v1", content=alias), session).id
      )
      for alias in topology["blocks"]
    }
    relations = {
      row["alias"]: seed_relation(
        blocks[row["from"]], blocks[row["to"]], row["content"], session
      ).id
      for row in topology["relations"]
    }
  try:
    yield {
      f"{kind}:{alias}": f"{kind}:{identity}"
      for kind, ids in (("block", blocks), ("relation", relations))
      for alias, identity in ids.items()
    }
  finally:
    with TestSession() as session, session.begin():
      session.connection().execute(
        sqlmodel.delete(BlockModel).where(sqlmodel.col(BlockModel.id).in_(blocks.values()))
      )


def _replace_refs(value: Any, refs: dict[str, str]) -> Any:
  if isinstance(value, dict):
    return {key: _replace_refs(item, refs) for key, item in value.items()}
  if isinstance(value, list):
    return [_replace_refs(item, refs) for item in value]
  if isinstance(value, str):
    return refs.get(value, value)
  return value


def _assert_contract(actual, expected):
  if isinstance(expected, dict):
    for key, value in expected.items():
      _assert_contract(actual[key], value)
  elif isinstance(expected, list):
    assert len(actual) == len(expected)
    for received, value in zip(actual, expected, strict=True):
      _assert_contract(received, value)
  elif isinstance(expected, float):
    assert actual == pytest.approx(expected, abs=1e-9, rel=0)
  else:
    assert actual == expected


@pytest.mark.database
@pytest.mark.parametrize("scenario", CASES["scenarios"], ids=lambda case: case["name"])
def test_program_scenario(async_runner, refs, scenario):
  assert async_runner.run(configured_decision_model()) is None
  result = async_runner.run(run_retrieval_program(_replace_refs(scenario["program"], refs)))
  actual = result.model_dump(mode="json", exclude_none=True, by_alias=True)
  for item in actual["items"]:
    item.pop("label", None)
  expected = _replace_refs(scenario["assert"], refs)
  _assert_contract(actual, expected)
  assert isinstance(actual["deterministic"], bool)
  assert all(
    ("deterministic" in step) == (step["op"] == "propagate") for step in actual["steps"]
  )
  # Check the complete item and reason shapes in addition to their values.
  for received, wanted in zip(actual["items"], expected["items"], strict=True):
    assert received.keys() == wanted.keys()
    for reason, expected_reason in zip(received["reasons"], wanted["reasons"], strict=True):
      assert reason.keys() == expected_reason.keys()


@pytest.mark.parametrize("scenario", CASES["invalid"], ids=lambda case: case["name"])
def test_rejects_invalid_program(async_runner, scenario, monkeypatch):
  async def unexpected_read(*args, **kwargs):
    pytest.fail("An invalid program must be rejected before reading")

  monkeypatch.setattr(
    "inkcre_core.business.retrieval_program.get_entity_records", unexpected_read
  )
  refs = {
    f"{kind}:{alias}": f"{kind}:{index}"
    for kind, aliases in (
      ("block", CASES["topology"]["blocks"]),
      ("relation", [row["alias"] for row in CASES["topology"]["relations"]]),
    )
    for index, alias in enumerate(aliases, 1)
  }
  with pytest.raises(InvalidRetrievalProgram) as error:
    async_runner.run(run_retrieval_program(_replace_refs(scenario["program"], refs)))
  assert error.value.code == scenario["assert"]["error"]


@pytest.mark.database
def test_seed_skips_missing_and_duplicate_refs_before_ranking(async_runner, refs):
  alpha, beta = refs["block:alpha"], refs["block:beta"]
  result = async_runner.run(
    run_retrieval_program(
      {
        "version": 1,
        "steps": [
          {
            "id": "s",
            "op": "seed",
            "entities": ["block:2147483647", beta, beta, alpha],
          }
        ],
        "output": "s",
      }
    )
  )
  assert [(item.entity, item.score) for item in result.items] == [(beta, 1), (alpha, 0.5)]


@pytest.mark.database
@pytest.mark.parametrize("operation", ["expand", "propagate"])
def test_high_fanout_reads_only_remaining_edges_plus_one(async_runner, operation):
  with TestSession() as session, session.begin():
    small, hub, target = [
      cast(int, block.id)
      for block in seed_blocks(
        [
          BlockForm(resolver="core.text.v1", content=label)
          for label in ("small", "hub", "target")
        ],
        session,
      )
    ]
    for index in range(2):
      seed_relation(small, target, f"small {index}", session)
    for index in range(128):
      seed_relation(hub, target, f"hub {index}", session)

  statements = []

  def record(_connection, cursor, statement, _parameters, _context, _many):
    statements.append((statement.lower(), cursor.rowcount))

  engine = ASYNC_DB_ENGINE.sync_engine
  event.listen(engine, "after_cursor_execute", record)
  try:
    result = async_runner.run(
      run_retrieval_program(
        {
          "version": 1,
          "steps": [
            {"id": "s", "op": "seed", "entities": [f"block:{small}", f"block:{hub}"]},
            {"id": "g", "op": operation, "from": "s", "direction": "out", "max_edges": 3},
          ],
          "output": "g",
        }
      )
    )
  finally:
    event.remove(engine, "after_cursor_execute", record)
    with TestSession() as session, session.begin():
      session.connection().execute(
        sqlmodel.delete(BlockModel).where(
          sqlmodel.col(BlockModel.id).in_((small, hub, target))
        )
      )
  assert all(statement.startswith("select") for statement, _ in statements)
  edge_reads = [(sql, count) for sql, count in statements if "from inkcre.relations" in sql]
  assert [count for _, count in edge_reads] == [4]
  assert all("limit" in sql for sql, _ in edge_reads)
  assert result.status == result.steps[-1].status == "limit_reached"
  (item,) = result.items
  assert item.entity == f"block:{target}"
  assert item.score == (1 if operation == "expand" else 0.5)


@pytest.mark.database
def test_sparse_frontier_batches_edges_and_similarities(async_runner, monkeypatch):
  with TestSession() as session, session.begin():
    root, sink, *leaves = [
      cast(int, block.id)
      for block in seed_blocks(
        [BlockForm(resolver="core.text.v1", content="sparse frontier")] * 1001, session
      )
    ]
    for leaf in leaves:
      seed_relation(root, leaf, "branch", session)
    for leaf in leaves[:2]:
      seed_relation(leaf, sink, "branch", session)

  edge_rows = []
  similarity_batches = []

  def record(_connection, cursor, statement, _parameters, _context, _many):
    if "from inkcre.relations" in statement.lower():
      edge_rows.append(cursor.rowcount)

  async def similarity_reader(query, profile):
    async def read(ids):
      similarity_batches.append(ids)
      return dict.fromkeys(ids, 1.0)

    return read

  monkeypatch.setattr(
    SemanticRetrievalManager, "relation_similarity_reader", similarity_reader
  )
  engine = ASYNC_DB_ENGINE.sync_engine
  event.listen(engine, "after_cursor_execute", record)
  try:
    result = async_runner.run(
      run_retrieval_program(
        {
          "version": 1,
          "steps": [
            {"id": "s", "op": "seed", "entities": [f"block:{root}"]},
            {
              "id": "g",
              "op": "propagate",
              "from": "s",
              "direction": "out",
              "max_expansions": 1000,
              "similarity": True,
              "query": "sparse",
            },
          ],
          "output": "g",
        }
      )
    )
  finally:
    event.remove(engine, "after_cursor_execute", record)
    with TestSession() as session, session.begin():
      session.connection().execute(
        sqlmodel.delete(BlockModel).where(
          sqlmodel.col(BlockModel.id).in_((root, sink, *leaves))
        )
      )
  assert edge_rows == [999, 2]
  assert [len(batch) for batch in similarity_batches] == [999, 2]
  assert result.steps[-1].similarity_missing == 0
  assert result.status == "limit_reached"
  reached = next(item for item in result.items if item.entity == f"block:{sink}")
  assert reached.score == 0.5 / 999


@pytest.mark.database
def test_positive_activation_can_keep_zero_contribution_reason(async_runner):
  with TestSession() as session, session.begin():
    a, b, c = [
      cast(int, block.id)
      for block in seed_blocks(
        [BlockForm(resolver="core.text.v1", content="underflow")] * 3, session
      )
    ]
    first = seed_relation(a, b, "tiny", session).id
    seed_relation(a, b, "tiny", session)
    last = seed_relation(b, c, "normal", session).id
  try:
    result = async_runner.run(
      run_retrieval_program(
        {
          "version": 1,
          "steps": [
            {"id": "s", "op": "seed", "entities": [f"block:{a}"]},
            {
              "id": "p",
              "op": "propagate",
              "from": "s",
              "direction": "out",
              "depth": 2,
              "decay": 0.5,
              "min_activation": 0,
              "relation_weights": {"tiny": 2e-323},
            },
          ],
          "output": "p",
        }
      )
    )
  finally:
    with TestSession() as session, session.begin():
      session.connection().execute(
        sqlmodel.delete(BlockModel).where(sqlmodel.col(BlockModel.id).in_((a, b, c)))
      )
  item = next(item for item in result.items if item.entity == f"block:{c}")
  assert item.score == 5e-324
  (reason,) = item.reasons
  assert reason.kind == "propagation"
  assert reason.relations == (f"relation:{first}", f"relation:{last}")
  assert reason.contribution == 0
