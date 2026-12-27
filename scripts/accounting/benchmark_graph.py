"""Measure synthetic graph writes and balance queries on a disposable local database."""

import argparse
import asyncio
from collections.abc import Iterator
from fractions import Fraction
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

from pydantic import TypeAdapter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.accounting.synthetic_ledger import Block, Edge, Row, lines
from scripts.benchmark_database import benchmark_core, positive
from inkcre_core import Core
from inkcre_core.business.info_base.services import RelationService
from inkcre_core.persistence.info_base.aggregation import relation_aggregate_statement
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.aggregation import (
  AggregateEdge,
  AggregateField,
  AggregateFilter,
  RelationAggregateQuery,
)
from inkcre_core.schemas.info_base import BlockForm, row_id
from inkcre_core.schemas.info_base.relation import RelationCreateForm


POSTING = "extensions.accounting.posting.v1"
ROW = TypeAdapter(Row)
type Balances = dict[tuple[int, str], tuple[int, Fraction]]


def batches(path: Path) -> Iterator[tuple[list[Block], list[tuple[int, Edge]]]]:
  blocks: list[Block] = []
  edges: list[tuple[int, Edge]] = []
  with path.open("rb") as graph:
    for number, line in enumerate(graph, 1):
      try:
        row = ROW.validate_json(line, strict=True)
      except ValueError:
        raise SystemExit(
          f"{path}:{number}: 需要合成账簿的 block 或 relation 记录"
        ) from None
      if row[0] == "block":
        blocks.append(row)
        if len(blocks) == 2000:
          yield blocks, edges
          blocks, edges = [], []
      else:
        edges.append((number, row))
  yield blocks, edges


async def load(path: Path) -> tuple[dict[int, int], int]:
  ids: dict[int, int] = {}
  count = 0
  async with graph_uow() as uow:
    for blocks, edges in batches(path):
      rows = await uow.blocks.create_many(
        BlockForm(resolver=r, content=json.dumps(data)) for _, _, r, data in blocks
      )
      for (_, key, _, _), block in zip(blocks, rows, strict=True):
        ids[key] = row_id(block)
      await uow.relations.create_many(
        RelationCreateForm(from_block_id=ids[a], to_block_id=ids[b], content=label)
        for _, (_, a, b, label) in edges
      )
      count += len(edges)
  return ids, count


def expected_balances(path: Path) -> Balances:
  """Check the same batches before allocating a database. Use independent exact sums."""
  totals: Balances = {}
  postings: dict[int, tuple[str, Fraction]] = {}
  known: set[int] = set()
  for blocks, edges in batches(path):
    for _, key, resolver, data in blocks:
      if key in known:
        raise SystemExit(f"{path}: 重复的块编号 {key}")
      known.add(key)
      if resolver == POSTING:
        try:
          side, amount = data["side"], Fraction(str(data["base_value"]))
          if side not in ("debit", "credit"):
            raise ValueError
        except (KeyError, ValueError, ZeroDivisionError):
          raise SystemExit(f"{path}: 分录 {key} 的借贷方向或金额无效") from None
        postings[key] = side, amount
    for number, (_, origin, target, label) in edges:
      for key in (origin, target):
        if key not in known:
          raise SystemExit(f"{path}:{number}: 关系引用了缺失的块 {key}")
      if label == "account":
        if origin not in postings:
          raise SystemExit(f"{path}:{number}: 需要一条未关联科目的分录")
        side, value = postings.pop(origin)
        count, subtotal = totals.get((target, side), (0, Fraction()))
        totals[target, side] = count + 1, subtotal + value
  if 1 not in known or postings or not totals:
    raise SystemExit(f"{path}: 需要账簿块 1，且每条分录都要关联科目")
  if sum(value if side == "debit" else -value for (_, side), (_, value) in totals.items()):
    raise SystemExit(f"{path}: 借贷不平衡")
  return totals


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


async def benchmark(
  core: Core, graph: Path, plan_dir: Path, repetitions: int, totals: Balances
) -> dict:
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
  expected = {(ids[account], side): balance for (account, side), balance in totals.items()}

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
  for label, account in (("all-accounts", None), ("one-account", next(iter(expected))[0])):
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
  parser.add_argument(
    "graph", type=Path, nargs="?", help="读取现有合成账簿 JSONL，省略时生成临时数据"
  )
  parser.add_argument("--isolated", action="store_true", help="使用临时 Docker 数据库")
  parser.add_argument(
    "--postings", type=positive, help="生成的模拟分录数，默认 2000，须为偶数"
  )
  parser.add_argument(
    "--plan-dir",
    type=Path,
    default=Path(".runtime/benchmarks/aggregate"),
    help="执行计划目录，默认 .runtime/benchmarks/aggregate",
  )
  parser.add_argument("--repetitions", type=positive, default=5)
  args = parser.parse_args()
  if args.graph and not args.graph.is_file():
    parser.error(f"找不到合成账簿文件 {args.graph}")
  if args.graph and args.postings:
    parser.error("use either a graph file or --postings")
  if args.postings and args.postings % 2:
    parser.error("--postings must be even")
  with TemporaryDirectory() as directory:
    graph = args.graph or Path(directory) / "ledger.jsonl"
    if not args.graph:
      with graph.open("w", encoding="utf-8") as target:
        target.writelines(lines(args.postings or 2000, 100, 20))
    totals = expected_balances(graph)
    args.plan_dir.mkdir(parents=True, exist_ok=True)
    async with benchmark_core(
      args.isolated, "inkcre_stage1_", variable="STAGE1_BENCH_DATABASE_URL"
    ) as core:
      result = await benchmark(core, graph, args.plan_dir, args.repetitions, totals)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
  asyncio.run(main())
