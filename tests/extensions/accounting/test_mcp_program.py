"""Accounting through the MCP client, TCP transport and disposable PostgreSQL."""

from io import BytesIO
from uuid import uuid4

from openpyxl import load_workbook  # pyrefly: ignore[untyped-import]
import pytest

from app.middleware import create_peer_jwt
from app.settings import settings
from extensions.accounting.catalog import add_commodity, create_book, list_accounts
from extensions.accounting.domain import Book, Commodity
from extensions.accounting.graph import Graph
from inkcre_core.business.lexical_retrieval import LexicalRetrievalManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from inkcre_core.schemas.lexical_retrieval import LexicalMaintenanceOptions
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
  assert "accounting_bill_preview" in guide and len(guide) < 8100
  single = await query('help("accounting", "accounting_validate_drafts")')
  assert "class DraftValidation(" in single and "class ValidateDrafts(" in single
  assert "accounting_bill_preview" not in single
  assert (await query('help("accounting", "post")', error=True))["kind"] == "function_error"
  voucher_help = await query('help("accounting", "accounting_voucher")')
  assert all(
    f"{field}:" in voucher_help for field in ("dimensions", "memo", "position", "cash_flow")
  )
  complete = await query('help("accounting", "*")')
  assert "class DraftValidation(" in complete and "class VoucherQuery(" in complete
  assert "def accounting_post(" not in complete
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
  assert "def accounting_bill_post(" in guide and len(guide) < 17100
  assert "def accounting_post(" in guide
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
  report["period"] = "2026Q4"
  quarter = await query(f"accounting_report({report!r})")
  assert (quarter["period"], quarter["start"], quarter["end"]) == (
    "2026-Q4",
    "2026-10-01",
    "2026-12-31",
  )
  xlsx = f"accounting_export({{**{report!r}, 'format': 'xlsx'}})"
  link = (await query(xlsx))["url"]
  file = await mcp.browser.get(link)
  assert file.status_code == 200
  assert file.headers["content-disposition"].endswith("accounting-report.xlsx")
  workbook = load_workbook(BytesIO(file.content), read_only=True)
  assert "精度说明" in workbook.sheetnames
  assert workbook["报表"]["B2"].value == "2026-Q4"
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
  party_args = {**args, "account": chart["1122"], "party": party}
  party_balance = await query(f"accounting_party_balances({party_args!r})")
  (party_row,) = party_balance["rows"]
  assert party_row["open_items"] and not party_row["party_missing"]
  assert party_row["balance"] == "0" and party_row["posted_balance"] == "0"
  assert party_balance["scope"]["basis"] == "posted"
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
  # Both sides of a settlement lead back to it.
  sides = await mcp.client.call_tool(
    "read_blocks", {"blocks": [item["id"] for item in items]}
  )
  for side in sides.structured_content["results"]:
    assert (settled["id"], "核销 12.34") in {
      (link["id"], link["label"]) for link in side["content"]["links"]
    }
  revoke = {"book": book, "settlement": settled["id"], "body": {"reason": "撤销测试"}}
  assert (await action(f"accounting_revoke_settlement({revoke!r})"))["revoked"][
    "reason"
  ] == "撤销测试"
  assert len((await query(open_query))["rows"]) == 2


@pytest.mark.database
def test_native_tools_trace_a_voucher_to_its_source(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await trace(mcp)

  async_runner.run(journey())


async def trace(mcp):
  async def native(tool, **arguments):
    result = await mcp.client.call_tool(tool, arguments)
    assert not result.is_error, result
    return result.structured_content

  async def read(block):
    return (await native("read_blocks", blocks=[block]))["results"][0]["content"]

  def related(record, relation, direction="out"):
    return [
      (item["id"], item["label"])
      for item in record["links"]
      if (item["relation"], item["direction"]) == (relation, direction)
    ]

  mcp.grant(write=True)
  async with graph_uow() as uow:
    graph = Graph(uow)
    created = await create_book(
      graph,
      Book.model_validate(
        {
          "name": "原生检索",
          "entity": "原生检索",
          "base_currency": {"code": "CNY"},
          "template": "small-enterprise-cn",
        }
      ),
    )
    book = created["id"]
    chart = {item["code"]: item["id"] for item in await list_accounts(graph, book)}
    dollar = await add_commodity(graph, book, Commodity(code="USD"))
    source = await uow.blocks.create(
      BlockForm(resolver="core.text.v1", content="微信支付账单原件")
    )
  number = uuid4().int
  party = await mcp.action(
    f"accounting_create_party({{'book': {book}, 'party': {{'name': '星河贸易'}}}})"
  )
  entry = {
    "book": book,
    "voucher": {
      "date": "2026-12-10",
      "memo": "收回货款",
      "reference": f"wechat:{number}",
      "evidence": [source.id],
      "lines": [
        {"account_id": chart["1002"], "side": "debit", "value": "12.34"},
        {
          "account_id": chart["1122"],
          "side": "credit",
          "value": "12.34",
          "dimensions": {"party": party["id"], "project": source.id},
        },
      ],
    },
  }
  posted = await mcp.action(
    f"v = accounting_create_draft({entry!r})\n"
    f"accounting_post({{'book': {book}, 'tx': v['id']}})"
  )
  assert posted["evidence"] == [source.id]
  await LexicalRetrievalManager.maintain(
    LexicalMaintenanceOptions(after_block=posted["id"] - 1, max_records=10)
  )

  # From the source's number alone to the voucher, its entries and the original.
  hits = await native("query", query=str(number), features=["lexical"])
  assert [hit["entity"] for hit in hits["results"]] == [f"block:{posted['id']}"]
  voucher = await read(posted["id"])
  assert [(line["account"], line["value"]) for line in voucher["lines"]] == [
    ("1002 银行存款", "12.34"),
    ("1122 应收账款", "12.34"),
  ]
  assert voucher["lines"][1]["dimension_names"] == {
    "party": "星河贸易",
    "project": None,
  }
  assert related(voucher, "evidence") == [(source.id, None)]
  assert await read(source.id) == "微信支付账单原件"

  reversal = await mcp.action(
    f"accounting_reverse({{'book': {book}, 'tx': {posted['id']}, "
    "'body': {'date': '2026-12-11', 'reason': '验收冲销'}})"
  )
  voucher = await read(posted["id"])
  assert [identity for identity, _ in related(voucher, "reverses", "in")] == [
    reversal["id"]
  ]
  posting = await read(posted["lines"][1]["id"])
  assert related(posting, "account") == [(chart["1122"], "1122 应收账款")]
  assert related(posting, "dimension:party") == [(party["id"], "星河贸易")]
  assert [identity for identity, _ in related(posting, "posting", "in")] == [posted["id"]]
  # An account can have any number of postings, so reading it lists none.
  account = await read(chart["1122"])
  assert {item["direction"] for item in account["links"]} == {"out"}

  async def text(block):
    call = {"block": block, "method": "get_text", "arguments": {}}
    result = await native("invoke_resolver_methods", calls=[call])
    return result["results"][0]["result"]

  words = await text(posted["id"])
  assert "贷 1122 应收账款 12.34 CNY 本位币 12.34 星河贸易" in words
  assert f"已被冲销 2026-12-11" in words and f"block:{reversal['id']}" in words
  assert f"block:{posted['id']}" in await text(reversal["id"])

  # A foreign amount must not read as the base currency.
  foreign = {
    "date": "2026-12-12",
    "currency_id": dollar["id"],
    "exchange_rate": "7.2",
    "lines": [
      {
        "account_id": chart["1002"],
        "side": "debit",
        "value": "10",
        "quantity": "72",
        "base_value": "72",
      },
      {
        "account_id": chart["5001"],
        "side": "credit",
        "value": "10",
        "quantity": "72",
        "base_value": "72",
      },
    ],
  }
  converted = await mcp.action(
    f"v = accounting_create_draft({{'book': {book}, 'voucher': {foreign!r}}})\n"
    f"accounting_post({{'book': {book}, 'tx': v['id']}})"
  )
  assert "借 1002 银行存款 10 USD 科目数量 72 本位币 72" in await text(converted["id"])
