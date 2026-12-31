from collections import defaultdict
from contextlib import contextmanager
from datetime import date
from fractions import Fraction
from random import Random

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import event

from app.engine import ASYNC_DB_ENGINE
from extensions.accounting import catalog, journal, ledger, reports
from extensions.accounting.api import api
from extensions.accounting.domain import (
  Account,
  Book,
  Commodity,
  Reverse,
  Transfer,
  Voucher,
)
from extensions.accounting.graph import Graph, content
from extensions.accounting.monthly import SUMMARY
from inkcre_core.persistence.info_base.uow import graph_uow


@contextmanager
def record_sql():
  statements = []
  engine = ASYNC_DB_ENGINE.sync_engine

  def execute(conn, cursor, sql, parameters, context, executemany):  # noqa: PLR0913
    dates = {
      value
      for value in parameters.values()
      if isinstance(value, str) and len(value) == 10 and value[4] == value[7] == "-"
    }
    statements.append((sql, dates))

  def begin(conn):
    statements.append(("BEGIN", set()))

  def commit(conn):
    statements.append(("COMMIT", set()))

  listeners = {"before_cursor_execute": execute, "begin": begin, "commit": commit}
  for name, listener in listeners.items():
    event.listen(engine, name, listener)
  try:
    yield statements
  finally:
    for name, listener in listeners.items():
      event.remove(engine, name, listener)


async def seed_vouchers():
  rng = Random(736)
  async with graph_uow() as uow:
    graph = Graph(uow)
    book = (
      await catalog.create_book(
        graph, Book(name="月中汇总", entity="月中汇总", base_currency=Commodity(code="CNY"))
      )
    )["id"]
    usd = (await catalog.add_commodity(graph, book, Commodity(code="USD")))["id"]
    cash = (
      await catalog.add_account(
        graph,
        book,
        Account(code="bank", name="银行", category="asset", cash=True, commodity_id=usd),
      )
    )["id"]
    income = (
      await catalog.add_account(
        graph, book, Account(code="sales", name="销售", category="income")
      )
    )["id"]
    expense = (
      await catalog.add_account(
        graph, book, Account(code="expenses", name="支出", category="expense")
      )
    )["id"]
    retained = (
      await catalog.add_account(
        graph, book, Account(code="retained", name="留存", category="equity")
      )
    )["id"]
    docs = []
    for month in ("2025-11", "2025-12", "2026-01", "2026-02", "2026-04", "2026-06"):
      for day in (1, 5, 15, 16, 26):
        received = rng.choice((True, False))
        units = Fraction(rng.randint(1, 250), rng.choice((3, 7, 10, 13)))
        base = units * Fraction(7, 3)
        voucher = Voucher.model_validate(
          {
            "date": f"{month}-{day:02d}",
            "currency_id": usd,
            "exchange_rate": "7/3",
            "lines": [
              {
                "account_id": cash,
                "side": "debit" if received else "credit",
                "value": str(units),
                "base_value": str(base),
                "cash_flow": "receipts" if received else "payments",
              },
              {
                "account_id": income if received else expense,
                "side": "credit" if received else "debit",
                "value": str(units),
                "base_value": str(base),
                "quantity": str(base),
              },
            ],
          }
        )
        draft = await journal.draft(graph, book, voucher)
        docs.append(await journal.post(graph, book, draft["id"], None))
    ordinary = next(doc for doc in docs if doc["date"] == "2025-12-26")
    docs.append(
      await journal.reverse(
        graph, book, ordinary["id"], Reverse(date=date(2026, 1, 15), reason="跨月红字冲销")
      )
    )
    transfer = await journal.profit_transfer(
      graph, book, "2025-12", Transfer(account_id=retained)
    )
    assert transfer["lines"]
    docs.append(await journal.post(graph, book, transfer["id"], None))
    docs.append(
      await journal.reverse(
        graph, book, transfer["id"], Reverse(date=date(2026, 1, 16), reason="冲销损益结转")
      )
    )
  return book, {cash, income, expense, retained}, docs


def reference_balances(docs, start, end, account, field):
  result = dict.fromkeys(
    ("opening", "debit", "credit", "income_debit", "income_credit"), Fraction()
  )
  for doc in docs:
    if end is not None and doc["date"] > end:
      continue
    for line in doc["lines"]:
      if line["account_id"] != account:
        continue
      value = Fraction(line[field])
      side = line["side"]
      if start is not None and doc["date"] < start:
        result["opening"] += value if side == "debit" else -value
      else:
        result[side] += value
        if (
          field == "base_value"
          and doc["kind"] != "profit_transfer"
          and doc.get("original_kind") != "profit_transfer"
        ):
          result["income_" + side] += value
  result["closing"] = result["opening"] + result["debit"] - result["credit"]
  return result


async def check_balances(client, book, accounts, docs, start, end, raw_dates):  # noqa: PLR0913
  query = {
    "quantity": "true",
    **{key: value for key, value in (("start", start), ("end", end)) if value is not None},
  }
  with record_sql() as statements:
    response = await client.get(f"/books/{book}/ledgers/trial-balance", params=query)
  assert response.status_code == 200, response.text
  assert len(statements) <= (7 if raw_dates else 5), statements  # One coverage query.
  aggregates = [dates for sql, dates in statements if "denominator_totals" in sql]
  assert aggregates == ([raw_dates, raw_dates] if raw_dates else [])
  print(f"{start}..{end}: {len(statements)} database calls")
  rows = {row["id"]: row for row in response.json()["rows"]}
  assert rows.keys() == accounts
  async with graph_uow(repeatable_read=True) as uow:
    summary = await ledger.balances(Graph(uow), book, start, end)
  for identity, row in rows.items():
    base = reference_balances(docs, start, end, identity, "base_value")
    units = reference_balances(docs, start, end, identity, "quantity")
    for key in ("opening", "debit", "credit", "closing"):
      assert Fraction(row[key]) == base[key]
      assert Fraction(row["quantity"][key]) == units[key]
    assert summary[identity].income_debit == base["income_debit"]
    assert summary[identity].income_credit == base["income_credit"]


async def simulate_legacy_summaries(book):
  async with graph_uow() as uow:
    graph = Graph(uow)
    periods = {content(row)["key"]: row for row in await graph.children(book, "period")}
    december = content(periods["2025-12"])
    del december[SUMMARY]
    await graph.write(periods["2025-12"], december)
    february = content(periods["2026-02"])
    february[SUMMARY]["cash_accounts"] = None
    await graph.write(periods["2026-02"], february)


async def check_cash(book, docs):
  start, end = "2025-12-16", "2026-04-15"
  definition = {
    "kind": "cash-flow",
    "rows": [{"cash_flows": ["receipts", "payments"], "rules": []}],
  }
  async with graph_uow(repeatable_read=True) as uow:
    graph = Graph(uow)
    context = await catalog.load_book(graph, book)
    with record_sql() as statements:
      details, history = await reports.collect_details(
        graph, context, definition, [(start, end)], trace=False
      )
    assert not history
  assert len(statements) <= 3, statements
  assert statements[0][1] == {
    "2025-12-16",
    "2025-12-31",
    "2026-02-01",
    "2026-02-28",
    "2026-04-01",
    "2026-04-15",
  }
  expected = defaultdict(Fraction)
  for doc in docs:
    if start <= doc["date"] <= end:
      for line in doc["lines"]:
        if code := line.get("cash_flow"):
          value = Fraction(line["base_value"])
          expected[code] += value if line["side"] == "debit" else -value
  assert details[start, end].flows == expected
  assert details[start, end].unclassified_count == 0


async def exercise_boundaries():
  book, accounts, docs = await seed_vouchers()
  app = FastAPI()
  app.include_router(api)
  async with httpx.AsyncClient(
    transport=httpx.ASGITransport(app=app), base_url="http://accounting.test"
  ) as client:
    for start, end, raw_dates in (
      (None, None, set()),
      ("2025-12-01", "2026-02-28", set()),
      (None, "2026-06-15", {"2026-06-01", "2026-06-15"}),
      ("2026-01-15", None, {"2026-01-01", "2026-01-31"}),
      (
        "2025-12-16",
        "2026-02-15",
        {"2025-12-01", "2025-12-31", "2026-02-01", "2026-02-15"},
      ),
      ("2026-01-05", "2026-01-16", {"2026-01-01", "2026-01-16"}),
      ("2026-01-15", "2026-01-15", {"2026-01-01", "2026-01-15"}),
      (
        "2026-03-05",
        "2026-04-15",
        {"2026-03-01", "2026-03-31", "2026-04-01", "2026-04-15"},
      ),
    ):
      await check_balances(client, book, accounts, docs, start, end, raw_dates)
    with record_sql() as statements:
      response = await client.get(
        f"/books/{book}/ledgers/trial-balance", params={"end": "2026-06-15"}
      )
    assert response.status_code == 200, response.text
    assert len(statements) <= 6  # One coverage query.
    print(f"end=2026-06-15, base currency only: {len(statements)} database calls")

    await simulate_legacy_summaries(book)
    await check_balances(
      client, book, accounts, docs, None, "2026-01-31", {"2025-12-01", "2025-12-31"}
    )
    await check_cash(book, docs)


@pytest.mark.database
def test_midmonth_balances_against_postings(async_runner):
  async_runner.run(exercise_boundaries())
