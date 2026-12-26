"""Measure synthetic graph writes and balance queries on a disposable local database."""

import argparse
import asyncio
from collections import defaultdict
from fractions import Fraction
import json
import os
from pathlib import Path
import sys
from time import perf_counter

from sqlalchemy.engine import make_url

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from inkcre_core import Core
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.persistence.info_base.aggregation import relation_aggregate_statement
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.aggregation import (
  AggregateEdge,
  AggregateField,
  AggregateFilter,
  RelationAggregateQuery,
)
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.info_base.relation import RelationCreateForm


POSTING = "extensions.accounting.posting.v1"


async def load_batch(
  uow: GraphUnitOfWork,
  ids: dict[int, int],
  blocks: list[tuple[int, BlockForm]],
  edges: list[tuple[int, int, str]],
) -> None:
  created = await uow.blocks.create_many(form for _, form in blocks)
  for (local_id, _), block in zip(blocks, created, strict=True):
    assert block.id is not None
    ids[local_id] = block.id
  await uow.relations.create_many(
    RelationCreateForm(from_=ids[source], to_=ids[target], content=label)
    for source, target, label in edges
  )
  blocks.clear()
  edges.clear()


async def load(path: Path) -> tuple[dict[int, int], int]:
  ids: dict[int, int] = {}
  blocks: list[tuple[int, BlockForm]] = []
  edges: list[tuple[int, int, str]] = []
  relation_count = 0
  async with graph_uow() as uow:
    with path.open() as graph:
      for line in graph:
        kind, first, second, third = json.loads(line)
        if kind == "block":
          blocks.append((first, BlockForm(resolver=second, content=json.dumps(third))))
          if len(blocks) >= 2000:
            await load_batch(uow, ids, blocks, edges)
        else:
          edges.append((first, second, third))
          relation_count += 1
      await load_batch(uow, ids, blocks, edges)
  return ids, relation_count


def expected_balances(path: Path, ids: dict[int, int]):
  by_group: dict[tuple[int, str], tuple[int, Fraction]] = {}
  postings: dict[int, tuple[str, Fraction]] = {}
  with path.open() as graph:
    for line in graph:
      kind, first, second, third = json.loads(line)
      if kind == "block" and second == POSTING:
        postings[first] = third["side"], Fraction(third["base_value"])
      if kind == "relation" and third == "account":
        side, value = postings.pop(first)
        key = ids[second], side
        count, subtotal = by_group.get(key, (0, Fraction()))
        by_group[key] = count + 1, subtotal + value
  if postings:
    raise ValueError("posting blocks missing their account relations")
  return by_group


def balance_query(book: int, account: int | None) -> RelationAggregateQuery:
  filters = (
    AggregateFilter(AggregateField("book"), "eq", book),
    AggregateFilter(AggregateField("transaction", "state"), "eq", "posted"),
    AggregateFilter(AggregateField("transaction", "date"), "lte", "2026-12-31"),
  )
  if account is not None:
    filters += (AggregateFilter(AggregateField("account"), "eq", account),)
  return RelationAggregateQuery(
    edges=(
      AggregateEdge("account", "account", "out"),
      AggregateEdge("transaction", "posting", "in"),
      AggregateEdge("book", "book", "out", source="transaction"),
    ),
    resolvers=(("root", POSTING),),
    filters=filters,
    group_by=(AggregateField("account"), AggregateField(key="side")),
    sum_field=AggregateField(key="base_value"),
  )


async def benchmark(core: Core, graph: Path, plan_dir: Path, repetitions: int) -> dict:
  async with core.engine.connect() as connection:
    check = await connection.exec_driver_sql(
      "SELECT current_database(), pg_backend_pid(), current_setting('server_version'), "
      "(SELECT count(*) FROM inkcre.blocks), (SELECT count(*) FROM inkcre.relations)"
    )
    database, pid, version, existing_blocks, existing_relations = check.one()
    if not database.startswith("inkcre_stage1_") or existing_blocks or existing_relations:
      raise ValueError("benchmark requires a fresh, disposable inkcre_stage1_* database")

  started = perf_counter()
  ids, relations = await load(graph)
  write_ms = (perf_counter() - started) * 1000
  expected = expected_balances(graph, ids)
  net: dict[int, Fraction] = defaultdict(Fraction)
  for (account, side), (_, value) in expected.items():
    net[account] += value if side == "debit" else -value
  if sum(net.values()) != 0:
    raise RuntimeError("synthetic ledger is out of balance")

  async with core.engine.begin() as connection:
    await connection.exec_driver_sql("ANALYZE inkcre.blocks, inkcre.relations")
    sizes = (
      await connection.exec_driver_sql(
        "SELECT pg_database_size(current_database()), "
        "pg_total_relation_size('inkcre.blocks'), "
        "pg_total_relation_size('inkcre.relations'), "
        "(SELECT count(*) FROM inkcre.blocks), (SELECT count(*) FROM inkcre.relations), "
        "pg_backend_pid()"
      )
    ).one()
  if (sizes[3], sizes[4], sizes[5]) != (len(ids), relations, pid):
    raise RuntimeError("unexpected row counts or connection change")

  results = {}
  for label, account in (("all-accounts", None), ("one-account", next(iter(net)))):
    query = balance_query(ids[1], account)
    expected_rows = {
      key: value for key, value in expected.items() if account is None or key[0] == account
    }
    timings = []
    for _ in range(repetitions):
      start = perf_counter()
      rows = await RelationService.aggregate(query)
      timings.append(round((perf_counter() - start) * 1000, 3))
      if {row.key: (row.count, row.total) for row in rows} != expected_rows:
        raise RuntimeError(f"unexpected aggregate result for {label}")

    async with core.engine.connect() as connection:
      sql = relation_aggregate_statement(query).compile(
        dialect=connection.dialect, compile_kwargs={"literal_binds": True}
      )
      result = await connection.exec_driver_sql(f"EXPLAIN (ANALYZE, BUFFERS) {sql}")
      (plan_dir / f"{label}.plan.txt").write_text(
        "\n".join(result.scalars()) + "\n", encoding="utf-8"
      )
    results[label] = {"groups": len(expected_rows), "milliseconds": timings}

  return {
    "postgres": version,
    "blocks": len(ids),
    "relations": relations,
    "postings": sum(count for count, _ in expected.values()),
    "database_bytes": sizes[0],
    "blocks_bytes": sizes[1],
    "relations_bytes": sizes[2],
    "write_milliseconds": round(write_ms, 3),
    "queries": results,
  }


async def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("graph", type=Path)
  parser.add_argument("--plan-dir", type=Path, required=True)
  parser.add_argument("--repetitions", type=int, default=5)
  args = parser.parse_args()
  url = make_url(os.environ["STAGE1_BENCH_DATABASE_URL"])
  if url.host not in ("127.0.0.1", "::1") or not (
    url.database and url.database.startswith("inkcre_stage1_")
  ):
    parser.error("STAGE1_BENCH_DATABASE_URL must identify a local inkcre_stage1_* database")
  if args.repetitions < 1:
    parser.error("--repetitions must be positive")
  url = url.update_query_dict(
    {"options": "-csearch_path=inkcre,public -cmax_parallel_workers_per_gather=0"}
  )
  args.plan_dir.mkdir(parents=True, exist_ok=True)
  core = Core(url.render_as_string(hide_password=False))
  try:
    with core.bind():
      print(
        json.dumps(
          await benchmark(core, args.graph, args.plan_dir, args.repetitions), indent=2
        )
      )

  finally:
    await core.aclose()


if __name__ == "__main__":
  asyncio.run(main())
