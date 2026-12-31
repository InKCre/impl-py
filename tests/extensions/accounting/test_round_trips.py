from collections import Counter
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import event

from app.engine import ASYNC_DB_ENGINE
from extensions.accounting.api import api


@pytest.mark.database
def test_accounting_round_trips(async_runner):
  two, fifty = async_runner.run(measure())
  assert two == fifty
  limits = {
    "book": 9,
    "draft": 10,
    "post": 12,
    "reverse": 12,
    "reverse-new-period": 12,
    "settlement": 12,
    "transfer": 10,
    "balance-sheet": 8,
    "income-statement": 8,
    "cash-flow": 8,
    "cash-flow-trace": 8,
    "issue": 15,  # Includes the voucher coverage query.
  }
  assert two.keys() == limits.keys()
  for name, limit in limits.items():
    assert two[name] <= limit, (name, two[name], limit)


async def measure():
  application = FastAPI()
  application.include_router(api)
  engine = ASYNC_DB_ENGINE.sync_engine
  counts = Counter()

  def statement(conn, cursor, sql, parameters, context, executemany):  # noqa: PLR0913
    counts[sql.split()[0].upper()] += 1

  def begin(conn):
    counts["BEGIN"] += 1

  def commit(conn):
    counts["COMMIT"] += 1

  # Warm the test engine so connection setup SQL is outside the measurements.
  async with ASYNC_DB_ENGINE.connect():
    pass
  for name, listener in (
    ("before_cursor_execute", statement),
    ("begin", begin),
    ("commit", commit),
  ):
    event.listen(engine, name, listener)
  results = []
  try:
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=application), base_url="http://accounting.test"
    ) as client:
      for size in (2, 50):
        current = {}
        results.append(current)

        async def call(method, path, body=None, *, name=None):
          key = uuid4().hex if method == "POST" else None
          counts.clear()
          result = await client.request(
            method, path, json=body, headers={"Idempotency-Key": key} if key else None
          )
          assert result.is_success, (path, result.text)
          if name:
            current[name] = sum(counts.values())
            print(size, name, dict(counts))
          return result.json()

        book = (
          await call(
            "POST",
            "/books",
            {
              "name": "往返验收",
              "entity": "往返验收",
              "base_currency": {"code": "CNY"},
              "template": "small-enterprise-cn",
            },
            name="book",
          )
        )["id"]
        base = f"/books/{book}"
        chart = {
          item["code"]: item["id"]
          for item in await call("GET", base + "/accounts?tree=false")
        }
        bank, ar, sales, closing = (
          chart[code] for code in ("1002", "1122", "5001", "3104")
        )
        for index in range(size - 2):
          await call(
            "POST",
            base + "/accounts",
            {
              "code": f"additional-{index}",
              "name": f"附加科目 {index}",
              "category": "asset",
            },
          )
        definitions = {
          item["kind"]: item["id"]
          for item in await call("GET", base + "/report-definitions")
        }

        def line(account, side, *, party=False):
          return {
            "account_id": account,
            "side": side,
            "value": "10",
            "dimensions": {"party": book} if party else {},
          }

        async def draft(lines, *, name=None):
          return await call(
            "POST",
            base + "/transactions",
            {
              "date": "2026-03-04",
              "lines": lines,
              "evidence": [book],
            },
            name=name,
          )

        async def post(doc, *, name=None):
          return await call("POST", f"{base}/transactions/{doc['id']}/post", name=name)

        voucher = await draft(
          [line(bank, "debit"), line(sales, "credit", party=True)] * (size // 2),
          name="draft",
        )
        posted = await post(voucher, name="post")
        assert posted["number"] == 1 and len(posted["lines"]) == size
        reversed_doc = await call(
          "POST",
          f"{base}/transactions/{voucher['id']}/reverse",
          {"date": "2026-03-05", "reason": "测试"},
          name="reverse",
        )
        assert reversed_doc["number"] == 2 and reversed_doc["reverses_id"] == voucher["id"]
        receivable = await post(
          await draft([line(ar, "debit", party=True), line(sales, "credit")] * (size // 2))
        )
        payment = await post(
          await draft([line(bank, "debit"), line(ar, "credit", party=True)])
        )
        settled = await call(
          "POST",
          base + "/settlements",
          {
            "source_id": payment["lines"][1]["id"],
            "target_id": receivable["lines"][0]["id"],
            "amount": "10",
          },
          name="settlement",
        )
        assert settled["amount"] == "10"
        transfer = await call(
          "POST",
          base + "/periods/2026-03/profit-transfer",
          {"account_id": closing},
          name="transfer",
        )
        assert transfer["kind"] == "profit_transfer"
        await post(transfer)
        for kind in ("balance-sheet", "income-statement", "cash-flow"):
          path = f"{base}/reports/{definitions[kind]}"
          report = await call("GET", path + "?period=2026-03", name=kind)
          assert report["can_issue"], report["checks"]
          if kind == "cash-flow":
            traced = await call(
              "GET", path + "?period=2026-03&trace=true", name="cash-flow-trace"
            )
            assert traced["rows"] == report["rows"] and traced["trace"]
            issued = await call("POST", path + "/issue?period=2026-03", name="issue")
            assert issued["rows"] == report["rows"] and issued["trace"]

        other = await post(
          await draft(
            [line(bank, "debit"), line(sales, "credit", party=True)] * (size // 2)
          )
        )
        new_period = await call(
          "POST",
          f"{base}/transactions/{other['id']}/reverse",
          {"date": "2026-04-01", "reason": "跨期测试"},
          name="reverse-new-period",
        )
        assert new_period["number"] == 1 and new_period["reverses_id"] == other["id"]
  finally:
    for name, listener in (
      ("before_cursor_execute", statement),
      ("begin", begin),
      ("commit", commit),
    ):
      event.remove(engine, name, listener)
  return results
