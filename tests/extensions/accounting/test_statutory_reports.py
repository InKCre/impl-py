import csv
from datetime import date
from fractions import Fraction
from io import BytesIO, StringIO

from fastapi import FastAPI
import httpx
from openpyxl import load_workbook  # pyrefly: ignore [missing-import, untyped-import]
import pytest

from extensions.accounting import catalog, journal
from extensions.accounting.api import api
from extensions.accounting.domain import Book, Commodity, Line, Voucher
from extensions.accounting.graph import Graph
from extensions.accounting.report_rules import official_line_numbers, statutory_checks
from inkcre_core.persistence.info_base.uow import graph_uow


@pytest.mark.parametrize(
  ("kind", "count", "line_count"),
  [("balance-sheet", 11, 53), ("income-statement", 9, 32), ("cash-flow", 5, 22)],
)
def test_all_statutory_relations_apply_to_preexisting_template_definitions(
  kind, count, line_count
):
  definition = {"kind": kind, "origin": {"template": "small-enterprise-cn", "version": 1}}
  assert official_line_numbers(definition) == {
    str(line) for line in range(1, line_count + 1)
  }
  values = dict.fromkeys(official_line_numbers(definition), Fraction())
  checks = statutory_checks(definition, values)
  assert len(checks) == count
  assert all(check["ok"] for check in checks)
  for check in checks:
    line = check["line"]
    changed = values | {line: Fraction(-1, 3)}
    failed = next(
      item for item in statutory_checks(definition, changed) if item["key"] == check["key"]
    )
    assert not failed["ok"] and failed["difference"] == "-1/3"
    if check["operator"] == ">=":
      larger = values | {line: Fraction(1, 3)}
      okay = next(
        item for item in statutory_checks(definition, larger) if item["key"] == check["key"]
      )
      assert okay["ok"] and okay["difference"] == "0"
  del values["1"]
  assert any(
    not check["ok"] and check["problems"] == [{"missing_rows": ["1"]}]
    for check in statutory_checks(definition, values)
  )
  assert not statutory_checks({"kind": kind}, values)


@pytest.mark.database
def test_statutory_failure_in_comparison_and_draft_preview_can_export_but_not_issue(
  async_runner,
):
  async def run():
    async with graph_uow() as uow:
      graph = Graph(uow)
      book = (
        await catalog.create_book(
          graph,
          Book(
            name="小企业勾稽",
            entity="合成验证",
            base_currency=Commodity(code="CNY"),
            template="small-enterprise-cn",
          ),
        )
      )["id"]
      accounts = {
        row["code"]: row["id"] for row in await catalog.list_accounts(graph, book)
      }
      definitions = {
        item["kind"]: item["id"] for item in await catalog.definitions(graph, book)
      }

      async def voucher(day, debit, credit, value, *, post=True):
        draft = await journal.draft(
          graph,
          book,
          Voucher(
            date=date.fromisoformat(day),
            lines=[
              Line(account_id=accounts[account], side=side, value=value)
              for account, side in ((debit, "debit"), (credit, "credit"))
            ],
          ),
        )
        if post:
          await journal.post(graph, book, draft["id"], None)
        return draft["id"]

      await voucher("2026-01-01", "1002", "5001", "100")
      await voucher("2026-01-02", "5301", "1002", "10")
      await voucher("2026-02-01", "1002", "5301", "4")
      correcting = await voucher("2026-02-02", "1002", "5301", "7", post=False)

    application = FastAPI()
    application.include_router(api)
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=application), base_url=f"http://test/books/{book}/"
    ) as client:
      path = f"reports/{definitions['income-statement']}"
      params = {"period": "2026-02"}
      formal = (await client.get(path, params=params)).json()
      [failure] = [item for item in formal["checks"] if not item["ok"]]
      assert failure["scope"] == "comparison"
      assert (
        failure["line"] == "22"
        and failure["operator"] == ">="
        and failure["terms"] == {"23": 1}
      )
      assert (failure["left_value"], failure["right_value"], failure["difference"]) == (
        "-6",
        "0",
        "-6",
      )
      assert not formal["reconciliation_ok"] and not formal["can_issue"]
      assert (await client.post(f"{path}/issue", params=params)).status_code == 409

      spreadsheet = await client.get(path, params=params | {"format": "xlsx"})
      assert (
        spreadsheet.status_code == 200
        and spreadsheet.headers["x-accounting-reconciliation-ok"] == "false"
      )
      workbook = load_workbook(BytesIO(spreadsheet.content), read_only=True)
      try:
        headers, *checks = list(workbook["检查"].values)
        [failed] = [dict(zip(headers, item, strict=True)) for item in checks if not item[1]]
        assert (
          failed["scope"] == "comparison"
          and failed["line"] == "22"
          and failed["left_value"] == -6
        )
      finally:
        workbook.close()

      trial = (await client.get(path, params=params | {"include_drafts": True})).json()
      assert trial["reconciliation_ok"] and not trial["can_issue"]
      trial_export = await client.get(
        path, params=params | {"format": "csv", "include_drafts": True}
      )
      assert trial_export.status_code == 200 and trial_export.headers[
        "content-disposition"
      ].endswith("accounting-report-trial.csv")
      [income] = [
        row
        for row in csv.DictReader(StringIO(trial_export.content.decode("utf-8-sig")))
        if row["line"] == "22"
      ]
      assert (
        income["本月金额"],
        income["本年累计金额"],
        income["draft_difference"],
        income["comparison_draft_difference"],
      ) == ("11", "1", "7", "7")
      assert (income["basis"], income["role"], income["line_number"]) == (
        "posted_with_drafts",
        "statement",
        "22",
      )

      await client.post(f"transactions/{correcting}/post", json={})
      ready = (await client.get(path, params=params)).json()
      assert ready["can_issue"]
      assert (await client.post(f"{path}/issue", params=params)).status_code == 200

      balance_sheet = (
        await client.get(f"reports/{definitions['balance-sheet']}", params=params)
      ).json()
      helpers = {
        row["key"] for row in balance_sheet["rows"] if row["role"] == "calculation"
      }
      assert helpers == {"retained-posted", "earnings"}
      assert {
        row["line_number"] for row in balance_sheet["rows"] if row["role"] == "statement"
      } == set(range(1, 54))

  async_runner.run(run())
