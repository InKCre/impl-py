"""Execute every shared retrieval-program case on isolated PostgreSQL test data."""

import json
from pathlib import Path
from typing import Any, cast

import pytest
import sqlmodel

from inkcre_core.business.retrieval_program import (
  InvalidRetrievalProgram,
  run_retrieval_program,
)
from inkcre_core.business.retrieval_program.decision import configured_decision_model
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from tests.database import TestSession, seed_block, seed_relation

pytestmark = pytest.mark.database
CORPUS: dict[str, Any] = json.loads(
  (
    Path(__file__).resolve().parents[2]
    / "docs/_shared/contracts/retrieval-program.corpus.json"
  ).read_text()
)


@pytest.fixture(scope="module")
def refs():
  topology = CORPUS["topology"]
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


@pytest.mark.parametrize("scenario", CORPUS["scenarios"], ids=lambda case: case["name"])
def test_corpus_scenario(async_runner, refs, scenario):
  assert async_runner.run(configured_decision_model()) is None
  result = async_runner.run(run_retrieval_program(_replace_refs(scenario["program"], refs)))
  actual = result.model_dump(mode="json", exclude_none=True, by_alias=True)
  for item in actual["items"]:
    item.pop("label", None)
  expected = _replace_refs(scenario["assert"], refs)
  _assert_contract(actual, expected)
  # The shared corpus compares every reason and every reason field.
  for received, wanted in zip(actual["items"], expected["items"], strict=True):
    assert received.keys() == wanted.keys()
    for reason, expected_reason in zip(received["reasons"], wanted["reasons"], strict=True):
      assert reason.keys() == expected_reason.keys()


@pytest.mark.parametrize("scenario", CORPUS["invalid"], ids=lambda case: case["name"])
def test_corpus_rejects_invalid_program(async_runner, refs, scenario):
  with pytest.raises(InvalidRetrievalProgram) as error:
    async_runner.run(run_retrieval_program(_replace_refs(scenario["program"], refs)))
  assert error.value.code == scenario["assert"]["error"]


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
            "entities": ["block:-2147483648", beta, beta, alpha],
          }
        ],
        "output": "s",
      }
    )
  )
  assert [(item.entity, item.score) for item in result.items] == [(beta, 1), (alpha, 0.5)]
