"""Close and issue through a real MCP session and disposable PostgreSQL."""

import csv
from io import BytesIO, StringIO

from openpyxl import load_workbook  # pyrefly: ignore[untyped-import]
import pytest

from extensions.accounting.catalog import create_book
from extensions.accounting.domain import Book, Commodity
from extensions.accounting.graph import Graph
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extension_program.harness import serve_extension


@pytest.mark.database
def test_accounting_mcp_closing(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await close_and_issue(mcp)

  async_runner.run(journey())


async def close_and_issue(mcp):
  query, action = mcp.query, mcp.action
  async with graph_uow() as uow:
    graph = Graph(uow)
    settings = Book(
      name="期末验收",
      entity="期末验收",
      base_currency=Commodity(code="CNY"),
      template="small-enterprise-cn",
    )
    book = (await create_book(graph, settings))["id"]
    other_settings = settings.model_copy(update={"name": "另一账簿"})
    other = (await create_book(graph, other_settings))["id"]

  key = {"book": book, "period": "2026-02"}
  mcp.grant(write=False)
  guide = await query('help("accounting")')
  for name in ("issued_reports", "issued_report", "export_issued_report"):
    assert f"def accounting_{name}(" in guide
  for name in ("profit_transfer", "close_period", "issue_report"):
    assert f"def accounting_{name}(" not in guide
  listing = f"accounting_issued_reports({key!r})"
  assert await query(listing) == []
  chart = {
    item["code"]: item["id"]
    for item in await query(f"accounting_accounts({{'book': {book}}})")
  }
  definition = next(
    item["id"]
    for item in await query(f"accounting_report_definitions({{'book': {book}}})")
    if item["kind"] == "income-statement"
  )
  report = {**key, "definition": definition}
  issue = f"accounting_issue_report({report!r})"
  transfer_args = {**key, "body": {"account_id": chart["3103"], "actor": "制单"}}
  close_args = {**key, "body": {"reason": "二月结账", "actor": "复核"}}
  transfer = f"accounting_profit_transfer({transfer_args!r})"
  close = f"accounting_close_period({close_args!r})"
  mcp.grant(write=True)
  for script in (transfer, close, issue):
    assert (await query(script, error=True))["line"] == 1
  assert await action(transfer) is None

  async def sale(day, amount):
    args = {
      "book": book,
      "voucher": {
        "date": day,
        "lines": [
          {"account_id": chart["1002"], "side": "debit", "value": amount},
          {"account_id": chart["5001"], "side": "credit", "value": amount},
        ],
      },
    }
    return await action(
      f"v = accounting_create_draft({args!r})\n"
      f"accounting_post({{'book': {book}, 'tx': v['id']}})"
    )

  await sale("2026-01-20", "3")
  february = await sale("2026-02-01", "7")
  assert "profit transfer is pending" in (await action(close, error=True))["message"]
  first = await action(issue)
  assert set(first) == {"id", "period", "definition", "issued_at"}
  assert first["period"] == key["period"] and first["definition"]["id"] == definition
  assert await query(listing) == [first]
  assert f'"latest": {first["id"]}' in (await action(issue, error=True))["message"]

  draft = await action(transfer)
  assert draft["state"] == "draft" and draft["kind"] == "profit_transfer"
  assert draft["date"] == "2026-02-28" and draft["created_by"] == "制单"
  assert {(line["account_id"], line["side"], line["value"]) for line in draft["lines"]} == {
    (chart["5001"], "debit", "10"),
    (chart["3103"], "credit", "10"),
  }
  repeated = await action(transfer, error=True)
  assert f'"transaction_id": {draft["id"]}' in repeated["message"]
  await sale("2026-02-14", "5")
  stale = {"book": book, "tx": draft["id"]}
  assert "stale" in (await action(f"accounting_post({stale!r})", error=True))["message"]
  await action(f"accounting_delete_draft({stale!r})")
  reviewed = await action(transfer)
  assert [item["value"] for item in reviewed["lines"]] == ["15", "15"]
  post = f"accounting_post({{'book': {book}, 'tx': {reviewed['id']}}})"
  # A rejected issue rolls back the posting and close from this same action.
  assert (await action(f"{post}\n{close}\n{issue}", error=True))["line"] == 3
  assert (await query(f"accounting_period_status({key!r})"))["accepts_postings"]
  assert (await action(post))["state"] == "posted"
  assert await action(transfer) is None
  status = await action(close)
  assert status["closed"] and not status["accepts_postings"]
  assert status["history"][-1].items() >= {
    ("action", "close"),
    ("actor", "复核"),
    ("reason", "二月结账"),
  }
  assert "already in the requested state" in (await action(close, error=True))["message"]
  earlier = await query(
    f"accounting_period_status({{'book': {book}, 'period': '2026-01'}})"
  )
  assert not earlier["accepts_postings"] and not earlier["closed"]
  reissue = f"accounting_issue_report({{**{report!r}, 'previous': {first['id']}}})"
  second = await action(reissue)
  assert second["id"] != first["id"]
  assert f'"latest": {second["id"]}' in (await action(reissue, error=True))["message"]

  mcp.grant(write=False)
  assert await query(listing) == [second, first]
  saved = {"book": book, "report": first["id"]}
  original = await query(f"accounting_issued_report({saved!r})")
  assert "trace" not in original and "comparison_trace" not in original
  assert original["rows"][0]["value"] == "7" and original["rows"][0]["comparison"] == "10"
  live = await query(f"accounting_report({report!r})")
  assert live["rows"][0]["value"] == "12" and live["rows"][0]["comparison"] == "15"
  traced = await query(f"accounting_issued_report({{**{saved!r}, 'trace': True}})")
  assert [line["transaction_id"] for line in traced["trace"]["1"]] == [february["id"]]
  assert len(traced["comparison_trace"]["1"]) == 2
  wrong = {**saved, "book": other}
  for script in (
    f"accounting_issued_report({wrong!r})",
    f"accounting_export_issued_report({{**{wrong!r}, 'format': 'csv'}})",
  ):
    assert "not found" in (await query(script, error=True))["message"]
  assert await query(f"accounting_issued_reports({{**{key!r}, 'book': {other}}})") == []

  async def download(format_):
    args = {**saved, "format": format_}
    link = await query(f"accounting_export_issued_report({args!r})")
    response = await mcp.browser.get(link["url"])
    assert response.status_code == 200
    return response.content

  data = (await download("csv")).decode("utf-8-sig")
  assert list(csv.reader(StringIO(data)))[1][-2:] == ["7", "10"]
  workbook = load_workbook(BytesIO(await download("xlsx")), read_only=True)
  try:
    assert list(workbook["报表"].values)[1][-2:] == (7, 10)
  finally:
    workbook.close()
