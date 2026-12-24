"""Accounting through the MCP client, TCP transport and disposable PostgreSQL."""

from io import BytesIO

from openpyxl import load_workbook  # pyrefly: ignore[untyped-import]
import pytest

from app.middleware import create_peer_jwt
from app.settings import settings
from tests.extension_program.harness import serve_extension


@pytest.mark.database
def test_accounting_mcp_program(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await exercise(mcp)

  async_runner.run(journey())


async def exercise(mcp):
  query, action = mcp.query, mcp.action

  # REST owns setup outside of MCP's allowlist.
  token = create_peer_jwt(settings.jwt_secret)
  response = await mcp.browser.post(
    f"{mcp.origin}/accounting/books",
    headers={"Authorization": f"Bearer {token}"},
    json={
      "name": "MCP 验收",
      "entity": "MCP 验收",
      "base_currency": {"code": "CNY"},
      "template": "small-enterprise-cn",
    },
  )
  assert response.status_code == 200, response.text
  book = response.json()["id"]
  args = {"book": book}
  mcp.grant(write=False)
  guide = await query('help("accounting")')
  assert "def accounting_accounts(" in guide
  assert "def accounting_post(" not in guide and "```python" not in guide
  assert len(guide) < 6000
  chart = {
    item["code"]: item["id"] for item in await query(f"accounting_accounts({args!r})")
  }
  assert book in {item["id"] for item in await query("accounting_books({})")}
  assert await query(f"accounting_period_status({{**{args!r}, 'period': '2026-12'}})") == {
    "accepts_postings": True,
    "key": "2026-12",
    "closed": False,
    "start": "2026-12-01",
    "end": "2026-12-31",
    "sequences": {},
    "history": [],
  }

  voucher = {
    "book": book,
    "voucher": {
      "date": "2026-12-10",
      "memo": "MCP 验收",
      "reference": "bank:1",
      "lines": [
        {"account_id": chart["1002"], "side": "debit", "value": "9007199254740993.01"},
        {"account_id": chart["5001"], "side": "credit", "value": "9007199254740993.01"},
      ],
    },
  }
  draft = f"accounting_create_draft({voucher!r})"
  script = f"draft = {draft}\naccounting_post({{'book': {book}, 'tx': draft['id']}})"
  assert (await query(draft, error=True))["line"] == 1
  mcp.grant(write=True)
  guide = await query('help("accounting")')
  assert "def accounting_post(" in guide and len(guide) < 8000
  assert "The last expression is the script result." in guide
  source = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
  book_line, body = source.split("\n", 1)
  assert book_line == "book = 1"
  example = await action(f"book = {book}\n{body}")
  assert example["state"] == "draft"
  assert [line["base_value"] for line in example["lines"]] == ["1.00", "1.00"]
  removed = {"book": book, "tx": example["id"]}
  assert (await action(f"accounting_delete_draft({removed!r})"))["deleted"] is True

  # A rejected posting must not leave its draft behind.
  failed = await action(
    f"draft = {draft}\naccounting_post({{'book': {book}, 'tx': 2147483647}})", error=True
  )
  assert failed["line"] == 2 and "not found" in failed["message"]
  bad_amount = {
    **voucher,
    "voucher": {
      **voucher["voucher"],
      "lines": [{**line, "value": 1.25} for line in voucher["voucher"]["lines"]],
    },
  }
  rejected = await action(f"accounting_create_draft({bad_amount!r})", error=True)
  assert rejected["kind"] == "function_error" and rejected["line"] == 1
  assert (
    'voucher.lines.0.value: Amounts must be strings such as "12.34"' in rejected["message"]
  )
  assert (await query(f"accounting_vouchers({args!r})"))["total"] == 0

  posted = await action(script)
  assert (
    posted["state"] == "posted"
    and posted["lines"][0]["base_value"] == "9007199254740993.01"
  )

  # Running the same entry again finds the voucher instead of posting it twice.
  repeated = await action(script, error=True)
  assert '"reference"' in repeated["message"]
  assert f'"transaction_id": {posted["id"]}' in repeated["message"]
  listed = await query(f"accounting_vouchers({args!r})")
  assert [row["reference"] for row in listed["rows"]] == ["bank:1"]

  balance = await query(f"accounting_balances({args!r})")
  assert (
    next(row for row in balance["rows"] if row["code"] == "1002")["closing"]
    == "9007199254740993.01"
  )
  definition = next(
    item["id"]
    for item in await query(f"accounting_report_definitions({args!r})")
    if item["kind"] == "balance-sheet"
  )
  report = {"book": book, "definition": definition, "period": "2026-12"}
  assert (await query(f"accounting_report({report!r})"))["definition"][
    "kind"
  ] == "balance-sheet"
  xlsx = f"accounting_export({{**{report!r}, 'format': 'xlsx'}})"
  link = (await query(xlsx))["url"]
  file = await mcp.browser.get(link)
  assert file.status_code == 200
  assert file.headers["content-disposition"].endswith("accounting-report.xlsx")
  workbook = load_workbook(BytesIO(file.content), read_only=True)
  assert "精度说明" in workbook.sheetnames
  workbook.close()
  csv = (await query(f"accounting_export({{**{report!r}, 'format': 'csv'}})"))["url"]
  assert (await mcp.browser.get(csv)).headers["content-type"].startswith("text/csv")

  reversed_ = await action(
    f"accounting_reverse({{'book': {book}, 'tx': {posted['id']}, "
    "'body': {'date': '2026-12-10', 'reason': '验收冲销'}})"
  )
  assert reversed_["reverses_id"] == posted["id"]
  # The file keeps the figures it was exported with.
  assert (await mcp.browser.get(link)).content == file.content

  # Check the other write operations and discover the posting IDs to settle.
  new_party = {"book": book, "party": {"name": "MCP 往来单位"}}
  party = (await action(f"accounting_create_party({new_party!r})"))["id"]
  response = await mcp.browser.post(
    f"{mcp.origin}/accounting/books/{book}/parties",
    headers={"Authorization": f"Bearer {token}"},
    json=new_party["party"],
  )
  assert response.status_code == 200 and response.json()["id"] == party
  assert party in {row["id"] for row in await query(f"accounting_parties({args!r})")}
  # The reversal released the reference, so the corrected entry can use it.
  draft_row = await action(draft)
  tx = {"book": book, "tx": draft_row["id"]}
  edited_voucher = {**voucher["voucher"], "memo": "修改草稿"}
  edited = {**tx, "voucher": edited_voucher}
  del edited_voucher["reference"]
  kept = await action(f"accounting_edit_draft({edited!r})")
  assert (kept["memo"], kept["reference"]) == ("修改草稿", "bank:1")
  edited_voucher["reference"] = "bank:\x00"
  refused = await action(f"accounting_edit_draft({edited!r})", error=True)
  assert "voucher.reference" in refused["message"]
  assert (await action(f"accounting_delete_draft({tx!r})"))["deleted"] is True

  async def post_pair(debit, credit):
    lines = [
      {
        "account_id": account,
        "side": side,
        "value": "12.34",
        "dimensions": {"party": party} if account == chart["1122"] else {},
      }
      for account, side in ((debit, "debit"), (credit, "credit"))
    ]
    entry = {"book": book, "voucher": {"date": "2026-12-12", "lines": lines}}
    return await action(
      f"v = accounting_create_draft({entry!r})\n"
      f"accounting_post({{'book': {book}, 'tx': v['id']}})"
    )

  invoice = await post_pair(chart["1122"], chart["5001"])
  await post_pair(chart["1002"], chart["1122"])
  invoice_key = {"book": book, "tx": invoice["id"]}
  assert (await query(f"accounting_voucher({invoice_key!r})")) == invoice
  detail = await query(
    f"accounting_detail_ledger({{**{args!r}, 'account': {chart['1122']}}})"
  )
  assert [row["running_balance"] for row in detail["rows"]] == ["12.34", "0"]
  open_query = f"accounting_open_items({args!r})"
  items = (await query(open_query))["rows"]
  assert [row["remaining"] for row in items] == ["12.34", "12.34"]
  settle = {
    "book": book,
    "body": {
      "source_id": items[0]["id"],
      "target_id": items[1]["id"],
      "amount": "12.34",
    },
  }
  settled = await action(f"accounting_settle({settle!r})")
  assert (await query(open_query))["rows"] == []
  revoke = {"book": book, "settlement": settled["id"], "body": {"reason": "撤销测试"}}
  assert (await action(f"accounting_revoke_settlement({revoke!r})"))["revoked"][
    "reason"
  ] == "撤销测试"
  assert len((await query(open_query))["rows"]) == 2
