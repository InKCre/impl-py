"""Measure the accounting extension on one connection to a disposable local database."""

import argparse
import asyncio
from datetime import date
from fractions import Fraction
import gzip
import json
from pathlib import Path
import resource
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from extensions.accounting import gnucash, ledger, reports
from extensions.accounting.catalog import definitions as list_definitions
from extensions.accounting.graph import Graph
from scripts.benchmark_database import benchmark_core
from inkcre_core import Core
from inkcre_core.persistence.info_base.uow import graph_uow

CURRENCY = "<cmdty:space>ISO4217</cmdty:space><cmdty:id>CNY</cmdty:id>"


def generate(path: Path, postings: int, accounts: int) -> Fraction:
  """Generate joined pairs with real cash movement and an independently known total."""
  groups = ("gnc", "book", "act", "cmdty", "trn", "ts", "split")
  namespaces = " ".join(f'xmlns:{g}="http://www.gnucash.org/XML/{g}"' for g in groups)
  total = 0
  with gzip.open(path, "xt", encoding="utf-8", compresslevel=3) as output:
    output.write(f"<gnc-v2 {namespaces}><gnc:book><book:id>{uuid4().hex}</book:id>")
    for account in range(1, accounts + 1):
      kind = "BANK" if account % 2 else "INCOME"
      output.write(
        f"<gnc:account><act:name>Account {account}</act:name>"
        f"<act:id>{account:032x}</act:id><act:type>{kind}</act:type>"
        f"<act:commodity>{CURRENCY}</act:commodity></gnc:account>"
      )
    for voucher in range(postings // 2):
      day = date(2026, voucher % 12 + 1, (voucher // 12) % 28 + 1)
      bank = 2 * (voucher % (accounts // 2)) + 1
      cents = 100 + voucher % 9900
      total += cents
      identity = accounts + 1 + 3 * voucher
      output.write(
        f"<gnc:transaction><trn:id>{identity:032x}</trn:id>"
        f"<trn:currency>{CURRENCY}</trn:currency><trn:date-posted>"
        f"<ts:date>{day} 12:00:00 +0000</ts:date></trn:date-posted>"
        f"<trn:description>Synthetic voucher {voucher + 1}</trn:description><trn:splits>"
      )
      for line, account, signed in ((1, bank, cents), (2, bank + 1, -cents)):
        output.write(
          f"<trn:split><split:id>{identity + line:032x}</split:id>"
          f"<split:account>{account:032x}</split:account>"
          f"<split:reconciled-state>n</split:reconciled-state>"
          f"<split:value>{signed}/100</split:value>"
          f"<split:quantity>{signed}/100</split:quantity></trn:split>"
        )
      output.write("</trn:splits></gnc:transaction>")
    output.write("</gnc:book></gnc-v2>")
  return Fraction(total, 100)


async def database_stats(core: Core):
  async with core.engine.connect() as connection:
    result = await connection.exec_driver_sql("""
      SELECT current_database() AS database,
        pg_database_size(current_database()) AS database_bytes,
        current_setting('max_parallel_workers_per_gather')::int AS parallel_workers
    """)
    return result.mappings().one()


async def measure(core: Core, raw: bytes, expected: Fraction, postings: int) -> dict:
  before = await database_stats(core)
  assert before["parallel_workers"] == 0
  started = perf_counter()
  async with graph_uow() as uow:
    identity = await gnucash.stage_source(Graph(uow), raw, gnucash.ImportOptions())
  staging_time = perf_counter() - started
  started = perf_counter()
  async with graph_uow() as uow:
    preview = await gnucash.inspect_preview(Graph(uow), identity)
  preview_time = perf_counter() - started
  assert preview["can_commit"], preview["issues"][:4]
  started = perf_counter()
  async with graph_uow() as uow:
    result = await gnucash.commit(Graph(uow), preview["id"], {})
  commit_time = perf_counter() - started
  rss_bytes = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
  if sys.platform != "darwin":
    rss_bytes *= 1024

  book = result["book_id"]
  async with graph_uow() as uow:
    definitions = await list_definitions(Graph(uow), book)
    graph = Graph(uow)
    # Deliberately supply the imported chart's missing cash classification.
    for account in await graph.children(book, "account"):
      doc = json.loads(account.content)
      if doc["category"] == "income":
        await graph.write(account, {**doc, "cash_flow": "operating-receipts"})

  async with core.engine.begin() as connection:
    await connection.exec_driver_sql("ANALYZE inkcre.blocks, inkcre.relations")

  queries = {}
  started = perf_counter()
  async with graph_uow(repeatable_read=True) as uow:
    trial = await ledger.trial_balance(
      Graph(uow), book, "2026-01-01", "2026-12-31", quantity=False
    )
  queries["trial-balance"] = perf_counter() - started
  assert Fraction(trial["total"]["debit"]) == Fraction(trial["total"]["credit"]) == expected
  assert Fraction(trial["total"]["closing"]) == 0

  for definition in definitions:
    kind = definition["kind"]
    if kind == "trial-balance":
      continue
    started = perf_counter()
    async with graph_uow(repeatable_read=True) as uow:
      report = await reports.preview(Graph(uow), book, definition["id"], "2026")
    queries[kind] = perf_counter() - started
    assert report["can_issue"], report["checks"]
    assert any(Fraction(row["value"]) == expected for row in report["rows"])
  after = await database_stats(core)
  return {
    "database": before["database"],
    "connections": 1,
    "parallel_workers": 0,
    "analyzed_after_import": True,
    "trial_balance_quantity": False,
    "transactions": postings // 2,
    "postings": postings,
    "compressed_bytes": len(raw),
    "database_growth_bytes": after["database_bytes"] - before["database_bytes"],
    "preview_seconds": round(preview_time, 3),
    "upload_staging_seconds": round(staging_time, 3),
    "commit_seconds": round(commit_time, 3),
    "import_seconds": round(staging_time + preview_time + commit_time, 3),
    "import_peak_rss_bytes": rss_bytes,
    "query_seconds": {name: round(seconds, 3) for name, seconds in queries.items()},
  }


async def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("file", type=Path, nargs="?", help="另存生成的 GnuCash 样本到新文件")
  parser.add_argument("--isolated", action="store_true", help="使用临时 Docker 数据库")
  parser.add_argument(
    "--postings", type=int, help="分录数，隔离库默认 2000，手动选库默认 100000"
  )
  parser.add_argument("--accounts", type=int, default=100, help="科目数，默认 100")
  args = parser.parse_args()
  if args.postings is None:
    args.postings = 2000 if args.isolated else 100_000
  if any(value < 2 or value % 2 for value in (args.postings, args.accounts)):
    parser.error("postings and accounts must be positive multiples of two")
  if args.file and args.file.exists():
    parser.error(f"样本文件 {args.file} 已存在，请指定新文件")
  async with benchmark_core(
    args.isolated, "inkcre_stage2_bench", "inkcre_stage3_bench"
  ) as core:
    with TemporaryDirectory() as directory:
      sample = args.file or Path(directory) / "sample.gnucash.gz"
      expected = generate(sample, args.postings, args.accounts)
      result = await measure(core, sample.read_bytes(), expected, args.postings)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
  asyncio.run(main())
