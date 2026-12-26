"""Measure the accounting extension on one connection to a disposable local database."""

import argparse
import asyncio
from datetime import date
from fractions import Fraction
import gzip
import json
import os
from pathlib import Path
import resource
import sys
from time import perf_counter
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from extensions.accounting import gnucash, ledger, reports
from extensions.accounting.catalog import definitions as list_definitions
from extensions.accounting.graph import Graph
from inkcre_core import Core
from inkcre_core.persistence.info_base.uow import graph_uow

CURRENCY = "<cmdty:space>ISO4217</cmdty:space><cmdty:id>CNY</cmdty:id>"


def generate(path: Path, postings: int, accounts: int) -> Fraction:
  """Generate joined pairs with real cash movement and an independently known total."""
  groups = ("gnc", "book", "act", "cmdty", "trn", "ts", "split")
  namespaces = " ".join(f'xmlns:{g}="http://www.gnucash.org/XML/{g}"' for g in groups)
  total = 0
  with gzip.open(path, "wt", encoding="utf-8", compresslevel=3) as output:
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


async def database_stats(engine) -> dict:
  async with engine.connect() as connection:
    row = (
      (
        await connection.execute(
          text("""
        SELECT current_database() AS database,
          pg_database_size(current_database()) AS database_bytes,
          current_setting('max_parallel_workers_per_gather')::int AS parallel_workers
      """)
        )
      )
      .mappings()
      .one()
    )
  return dict(row)


async def measure(raw: bytes, expected: Fraction, postings: int) -> dict:
  url = make_url(os.environ["DATABASE_URL"])
  if url.host not in {"localhost", "127.0.0.1", "::1"} or not (
    url.database or ""
  ).startswith(("inkcre_stage2_bench", "inkcre_stage3_bench")):
    raise ValueError("use a dedicated loopback accounting benchmark database")
  engine = create_async_engine(url, pool_size=1, max_overflow=0, hide_parameters=True)
  core = Core(engine)
  try:
    before = await database_stats(engine)
    assert before["parallel_workers"] == 0
    with core.bind():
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

      async with engine.begin() as connection:
        await connection.execute(text("ANALYZE inkcre.blocks"))
        await connection.execute(text("ANALYZE inkcre.relations"))

      queries = {}
      started = perf_counter()
      async with graph_uow(repeatable_read=True) as uow:
        trial = await ledger.trial_balance(
          Graph(uow), book, "2026-01-01", "2026-12-31", quantity=False
        )
      queries["trial-balance"] = perf_counter() - started
      assert (
        Fraction(trial["total"]["debit"]) == Fraction(trial["total"]["credit"]) == expected
      )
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
    after = await database_stats(engine)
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
  finally:
    await core.aclose()
    await engine.dispose()


def main():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("file", type=Path)
  parser.add_argument("--postings", type=int, default=100_000)
  parser.add_argument("--accounts", type=int, default=100)
  args = parser.parse_args()
  if any(value < 2 or value % 2 for value in (args.postings, args.accounts)):
    parser.error("postings and accounts must be positive multiples of two")
  expected = generate(args.file, args.postings, args.accounts)
  print(
    json.dumps(
      asyncio.run(measure(args.file.read_bytes(), expected, args.postings)), indent=2
    )
  )


if __name__ == "__main__":
  main()
