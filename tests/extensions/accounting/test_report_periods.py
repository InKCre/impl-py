import csv
from datetime import date
from io import StringIO

from fastapi import FastAPI
import httpx
import pytest

from extensions.accounting import catalog, journal, reports
from extensions.accounting.api import api
from extensions.accounting.domain import Book, Commodity, Line, Problem, Voucher
from extensions.accounting.graph import Graph
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extension_program.harness import serve_extension


@pytest.mark.parametrize(
  ("month", "period", "start", "end"),
  [
    (1, "2026-Q4", "2026-10-01", "2026-12-31"),
    (12, "2023-Q1", "2023-12-01", "2024-02-29"),
    (12, "2023-Q2", "2024-03-01", "2024-05-31"),
    (12, "2023-Q3", "2024-06-01", "2024-08-31"),
    (12, "2023-Q4", "2024-09-01", "2024-11-30"),
    (12, "2023", "2023-12-01", "2024-11-30"),
    (12, "2024-02", "2024-02-01", "2024-02-29"),
  ],
)
def test_report_window(month, period, start, end):
  assert reports.window({"fiscal_start_month": month}, period) == (start, end)


@pytest.mark.parametrize("period", ["2026-Q0", "2026-Q5", "2026-Q01", "0000-Q4", "9999-Q4"])
def test_invalid_quarter(period):
  with pytest.raises(Problem, match="period"):
    reports.window({"fiscal_start_month": 4}, period)


async def quarterly_book():
  async with graph_uow() as uow:
    graph = Graph(uow)
    form = Book(
      name="跨年季报",
      entity="跨年季报",
      base_currency=Commodity(code="CNY"),
      fiscal_start_month=4,
      template="small-enterprise-cn",
    )
    book = (await catalog.create_book(graph, form))["id"]
    chart = {a["code"]: a["id"] for a in await catalog.list_accounts(graph, book)}
    reports_by_kind = {d["kind"]: d["id"] for d in await catalog.definitions(graph, book)}
    for day, value in (
      ("2026-03-31", "1"),
      ("2026-12-31", "2"),
      ("2027-01-01", "4"),
      ("2027-03-31", "8"),
      ("2027-04-01", "16"),
    ):
      voucher = Voucher(
        date=date.fromisoformat(day),
        lines=[
          Line(account_id=chart["1002"], side="debit", value=value),
          Line(account_id=chart["5001"], side="credit", value=value),
        ],
      )
      draft = await journal.draft(graph, book, voucher)
      await journal.post(graph, book, draft["id"], None)
    return book, reports_by_kind


@pytest.mark.database
def test_quarterly_statements_and_issued_snapshot(async_runner):
  async def run():
    book, definitions = await quarterly_book()
    app = FastAPI()
    app.include_router(api)
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url=f"http://test/books/{book}/"
    ) as client:
      params = {"period": "2026Q4"}
      assert (await client.get("periods/2026-Q4")).status_code == 422
      for kind, key in (("income-statement", "32"), ("cash-flow", "20")):
        path = f"reports/{definitions[kind]}"
        preview = (await client.get(path, params=params)).json()
        assert preview["period"] == "2026-Q4" and preview["can_issue"]
        assert (preview["start"], preview["end"]) == ("2027-01-01", "2027-03-31")
        assert preview["value_label"] == "本季金额"
        assert preview["comparison"] == {
          "label": "本年累计金额",
          "start": "2026-04-01",
          "end": "2027-03-31",
        }
        row = next(r for r in preview["rows"] if r["key"] == key)
        assert (row["value"], row["comparison"]) == ("12", "14")
        traced = (await client.get(path, params={**params, "trace": True})).json()
        assert traced["rows"] == preview["rows"]
        assert sorted(t["amount"] for t in traced["trace"][key]) == ["4", "8"]
        assert sorted(t["amount"] for t in traced["comparison_trace"][key]) == [
          "2",
          "4",
          "8",
        ]

      balance = f"reports/{definitions['balance-sheet']}"
      sheet = (await client.get(balance, params=params)).json()
      assert sheet["value_label"] == "期末余额"
      assert sheet["comparison"]["label"] == "年初余额"
      assert sheet["comparison"]["end"] == "2026-03-31"
      assets = next(r for r in sheet["rows"] if r["key"] == "30")
      assert (assets["value"], assets["comparison"]) == ("15", "1")

      trial = f"reports/{definitions['trial-balance']}"
      balances = (await client.get(trial, params=params)).json()
      assert "comparison" not in balances
      bank = next(r for r in balances["rows"] if r["label"].startswith("1002 "))
      assert (bank["opening"], bank["debit"], bank["closing"]) == ("3", "12", "15")

      income = f"reports/{definitions['income-statement']}"
      annual = (await client.get(income, params={"period": "2026"})).json()
      profit = next(r for r in annual["rows"] if r["key"] == "32")
      assert (profit["value"], profit["comparison"]) == ("14", "1")
      headers = {"Idempotency-Key": "quarterly-income"}
      issued = (await client.post(f"{income}/issue", params=params, headers=headers)).json()
      retry = await client.post(
        f"{income}/issue", params={"period": "2026-Q4"}, headers=headers
      )
      assert retry.json()["id"] == issued["id"]
      # A change in the fiscal calendar affects new previews only.
      changed = await client.patch(
        f"http://test/books/{book}", json={"fiscal_start_month": 1}
      )
      assert changed.status_code == 200
      assert (await client.get(income, params=params)).json()["start"] == "2026-10-01"
      saved = f"issued-reports/{issued['id']}"
      snapshot = (await client.get(saved)).json()
      assert snapshot["period"] == "2026-Q4" and snapshot["start"] == "2027-01-01"
      assert len(snapshot["trace"]["32"]) == 2
      assert len(snapshot["comparison_trace"]["32"]) == 3
      csv_file = await client.get(saved, params={"format": "csv"})
      rows = csv.DictReader(StringIO(csv_file.content.decode("utf-8-sig")))
      profit = next(r for r in rows if r["line"] == "32")
      assert profit["period"] == "2026-Q4"
      assert (profit["本季金额"], profit["本年累计金额"]) == ("12", "14")

  async_runner.run(run())


@pytest.mark.database
def test_quarterly_issues_in_scoped_mcp(async_runner, monkeypatch):
  async def run():
    book, definitions = await quarterly_book()
    other, foreign = await quarterly_book()
    async with serve_extension(monkeypatch, "inkcre/accounting", blocks=[book]) as mcp:
      short = {"book": book, "period": "2026Q4"}
      canonical = {**short, "period": "2026-Q4"}
      args = {**short, "definition": definitions["income-statement"]}
      book_key = {"book": book}
      lightweight = await mcp.query(f"accounting_report_definitions({book_key!r})")
      assert all("rows" not in item for item in lightweight)
      detail = await mcp.query(
        f"accounting_report_definitions({book_key | {'detail': True}!r})"
      )
      assert any(item["rows"] for item in detail)
      preview = await mcp.query(f"accounting_report({args | {'include_drafts': True}!r})")
      assert preview["scope"]["basis"] == "posted_with_drafts"
      assert preview["issue_blockers"] == ["draft_preview"]
      [net_profit] = [row for row in preview["rows"] if row["key"] == "32"]
      assert net_profit["role"] == "statement" and net_profit["line_number"] == 32
      balance = args | {"definition": definitions["balance-sheet"]}
      sheet = await mcp.query(f"accounting_report({balance!r})")
      [earnings] = [row for row in sheet["rows"] if row["key"] == "earnings"]
      assert earnings["role"] == "calculation" and earnings.get("line_number") is None
      trial_export = args | {"include_drafts": True, "format": "csv"}
      download = await mcp.query(f"accounting_export({trial_export!r})")
      assert download["reconciliation_ok"] and not download["can_issue"]
      assert download["scope"]["basis"] == "posted_with_drafts"
      assert download["failed_checks"] == []
      balances = await mcp.query(
        f"accounting_balances({book_key | {'include_drafts': True}!r})"
      )
      assert balances["scope"]["included_draft_ids"] == []
      mcp.grant(write=True)
      receipt = await mcp.action(f"accounting_issue_report({args!r})")
      assert receipt["period"] == canonical["period"]
      for key in (short, canonical):
        assert await mcp.query(f"accounting_issued_reports({key!r})") == [receipt]
      repeat = {**args, **canonical}
      denied = await mcp.action(f"accounting_issue_report({repeat!r})", error=True)
      assert f'"latest": {receipt["id"]}' in denied["message"]
      for wrong in ({"book": other}, {"definition": foreign["income-statement"]}):
        await mcp.action(f"accounting_issue_report({args | wrong!r})", error=True)
      mcp.sink.update_config({**mcp.sink.config.model_dump(), "blocks": [other]})
      saved = {"book": other, "report": receipt["id"]}
      await mcp.query(f"accounting_issued_report({saved!r})", error=True)
      export = {**saved, "format": "xlsx"}
      await mcp.query(f"accounting_export_issued_report({export!r})", error=True)
      assert not await mcp.query(f"accounting_issued_reports({short | {'book': other}!r})")

  async_runner.run(run())


@pytest.mark.database
def test_report_scope_and_non_posting_trial(async_runner):
  async def run():
    async with graph_uow() as uow:
      graph = Graph(uow)
      settings = Book(
        name="试算",
        entity="试算",
        base_currency=Commodity(code="CNY"),
        template="small-enterprise-cn",
      )
      book = (await catalog.create_book(graph, settings))["id"]
      chart = {a["code"]: a["id"] for a in await catalog.list_accounts(graph, book)}
      definitions = {d["kind"]: d["id"] for d in await catalog.definitions(graph, book)}
      usd = (await catalog.add_commodity(graph, book, Commodity(code="USD")))["id"]
    app = FastAPI()
    app.include_router(api)
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=app), base_url=f"http://test/books/{book}/"
    ) as client:

      async def draft(day, value, **fields):
        response = await client.post(
          "transactions",
          json={
            "date": day,
            "lines": [
              {"account_id": chart["1002"], "side": "debit", "value": value},
              {"account_id": chart["5001"], "side": "credit", "value": value},
            ],
            **fields,
          },
        )
        assert response.status_code == 200, response.text
        return response.json()["id"]

      async def review(identity, state):
        response = await client.post(
          f"transactions/{identity}/review",
          json={"state": state, "reason": "试算取舍", "actor": "复核"},
        )
        assert response.status_code == 200, response.text

      path = f"reports/{definitions['income-statement']}"
      params = {"period": "2026-Q2"}
      empty = (await client.get(path, params=params)).json()
      assert empty["reconciliation_ok"] and not empty["can_issue"]
      assert empty["issue_blockers"] == ["no_posted_activity"]
      assert empty["scope"]["opening_status"] == "no_prior_posted_activity"
      assert not empty["scope"]["period_closed"]
      active = await draft("2026-04-01", "10")
      isolated = (await client.get(path, params=params)).json()
      assert isolated["scope"]["period"]["draft"] == 1
      assert isolated["reconciliation"]["profit"] == "0" and not isolated["can_issue"]
      assert "unresolved_drafts" in isolated["issue_blockers"]
      assert (await client.post(f"{path}/issue", params=params)).status_code == 409

      jan = await draft("2026-01-01", "2")
      assert (await client.post(f"transactions/{jan}/post", json={})).status_code == 200
      apr = await draft("2026-04-02", "7")
      assert (await client.post(f"transactions/{apr}/post", json={})).status_code == 200
      opening_draft = await draft("2026-02-01", "3")
      held = await draft("2026-04-03", "5")
      await review(held, "held")
      excluded = await draft("2026-04-04", "90")
      await review(excluded, "excluded")
      incomplete = await draft("2026-04-05", "8", currency_id=usd)
      future = await draft("2026-07-01", "100")
      formal = (await client.get(path, params=params)).json()
      assert formal["scope"]["opening"] == {
        "posted": 1,
        "draft": 1,
        "held": 0,
        "excluded": 0,
      }
      assert formal["scope"]["period"] == {
        "posted": 1,
        "draft": 2,
        "held": 1,
        "excluded": 1,
      }
      assert formal["comparison_scope"]["period"]["draft"] == 3
      assert formal["reconciliation"]["profit"] == "7" and not formal["can_issue"]

      trial = (
        await client.get(path, params=params | {"include_drafts": True, "trace": True})
      ).json()
      assert trial["reconciliation"]["profit"] == "17" and not trial["can_issue"]
      assert set(trial["scope"]["included_draft_ids"]) == {active, opening_draft}
      assert {item["id"]: item["reason"] for item in trial["scope"]["excluded_drafts"]} == {
        held: "held",
        excluded: "excluded",
        incomplete: "incomplete_amounts",
      }
      profit = next(row for row in trial["rows"] if row["key"] == "32")
      assert (profit["value"], profit["draft_difference"]) == ("17", "10")
      assert (profit["comparison"], profit["comparison_draft_difference"]) == ("22", "13")
      assert {line["transaction_id"] for line in trial["trace"]["32"]} == {apr, active}
      assert {line["transaction_id"] for line in trial["comparison_trace"]["32"]} == {
        jan,
        apr,
        active,
        opening_draft,
      }
      balance = (
        await client.get(
          "ledgers/trial-balance",
          params={
            "start": "2026-04-01",
            "end": "2026-06-30",
            "include_drafts": True,
            "quantity": True,
          },
        )
      ).json()
      bank = next(row for row in balance["rows"] if row["code"] == "1002")
      assert (bank["opening"], bank["debit"], bank["closing"]) == ("5", "17", "22")
      assert bank["draft_difference"] == {
        "opening": "3",
        "debit": "10",
        "credit": "0",
        "closing": "13",
      }
      assert bank["quantity"]["draft_difference"] == bank["draft_difference"]
      cash = (
        await client.get(
          f"reports/{definitions['cash-flow']}", params=params | {"include_drafts": True}
        )
      ).json()
      assert cash["reconciliation"]["cash_change"] == "17"
      assert cash["reconciliation_ok"]
      assert (await client.get(path, params=params)).json() == formal
      assert (await client.get(f"transactions/{active}")).json()["state"] == "draft"

      for identity in (active, opening_draft, held, incomplete):
        await review(identity, "excluded")
      ready = (await client.get(path, params=params)).json()
      assert ready["can_issue"] and not ready["scope"]["period_closed"]
      draft_query = params | {"include_drafts": True}
      assert (await client.post(f"{path}/issue", params=draft_query)).status_code == 422
      exported = await client.get(path, params=draft_query | {"format": "csv"})
      assert exported.status_code == 200
      assert exported.headers["x-accounting-basis"] == "posted_with_drafts"
      [profit] = [
        row
        for row in csv.DictReader(StringIO(exported.content.decode("utf-8-sig")))
        if row["line"] == "32"
      ]
      assert profit["draft_difference"] == "0" and profit["basis"] == "posted_with_drafts"
      transfer = (
        await client.post(
          "periods/2026-06/profit-transfer", json={"account_id": chart["3103"]}
        )
      ).json()
      assert (
        await client.post(f"transactions/{transfer['id']}/post", json={})
      ).status_code == 200
      assert (
        await client.post("periods/2026-06/close", json={"reason": "完成"})
      ).status_code == 200
      closed = (await client.get(path, params=params)).json()
      assert closed["can_issue"] and closed["scope"]["period_closed"]
      assert (await client.post(f"{path}/issue", params=params)).status_code == 200
      # A quiet quarter with prior activity is distinct from an entirely empty book.
      await review(future, "excluded")
      quiet = (await client.get(path, params={"period": "2026-Q3"})).json()
      assert quiet["can_issue"] and quiet["scope"]["period"]["posted"] == 0
      assert quiet["scope"]["opening"]["posted"] > 0

  async_runner.run(run())
