"""REST personal bills, using the same fictional exports as the MCP journey."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from tests.asgi import peer_headers, router_client
from tests.extensions.accounting.bill_samples import ALIPAY, BANK_A


async def _upload(source: Path, name: str) -> int:
  from run import core_router

  async with router_client(core_router) as client:
    response = await client.post(
      "/files",
      params={"filename": name},
      content=source.read_bytes(),
      headers=peer_headers(),
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.database
async def test_bill_rest_full_flow_and_contract(accounting):
  accounting.grant(write=True)
  auth = peer_headers()
  origin = f"{accounting.origin}/accounting"

  async def rest(method, path, body=None, *, status=200, key=None):
    headers = auth | ({"Idempotency-Key": key} if key else {})
    response = await accounting.browser.request(
      method, origin + path, json=body, headers=headers
    )
    assert response.status_code == status, (method, path, response.text)
    return response.json()

  schema_response = await accounting.browser.get(f"{accounting.origin}/openapi.json")
  assert schema_response.status_code == 200
  schema = schema_response.json()
  routes = {
    "import": "post",
    "payment-methods": "patch",
    "preview": "post",
    "generate": "post",
    "post": "post",
  }
  for path, verb in routes.items():
    operation = schema["paths"][f"/accounting/books/{{book}}/bills/{path}"][verb]
    assert operation["requestBody"]["content"]["application/json"]["schema"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]

  body = {
    "name": f"REST 账单验收 {uuid4()}",
    "entity": "REST 账单验收",
    "base_currency": {"code": "CNY"},
    "template": "personal-cn",
  }
  book = (await rest("POST", "/books", body, key=uuid4().hex))["id"]
  base = f"/books/{book}"
  chart = {
    row["code"]: row["id"] for row in await rest("GET", base + "/accounts?tree=false")
  }
  file_id = await _upload(ALIPAY, f"虚构支付宝账单-{uuid4().hex}.csv")
  bank_id = await _upload(BANK_A, f"虚构建行账单-{uuid4().hex}.xls")
  bills = base + "/bills/"

  async def preview(args, *, status=200):
    return await rest("POST", bills + "preview", args, status=status)

  async def generate(args, review, **options):
    data = {**args, "token": review["token"], **options}
    return await rest("POST", bills + "generate", data, key=uuid4().hex)

  source = {"file": file_id}
  denied = await accounting.browser.post(origin + bills + "import", json=source)
  assert denied.status_code == 401
  missing = await rest("POST", "/books/2147483647/bills/preview", {}, status=404)
  assert missing["issues"][0]["field"] == "book"
  reversed_dates = await preview({"start": "2031-06-30", "end": "2031-06-01"}, status=422)
  assert reversed_dates["issues"][0]["field"] == "start"

  key = uuid4().hex
  imported = await rest("POST", bills + "import", source, key=key)
  assert imported["added"] == 10 and imported["duplicates"] == 0
  assert imported["file"] == file_id and imported["unmapped"]
  assert await rest("POST", bills + "import", source, key=key) == imported
  repeated = await rest("POST", bills + "import", source, key=uuid4().hex)
  assert repeated["added"] == 0 and repeated["duplicates"] == repeated["count"] == 10
  bank = await rest("POST", bills + "import", {"file": bank_id}, key=uuid4().hex)
  assert bank["added"] == 15 and bank["duplicates"] == 0

  methods = {
    "建行账户(6200000000000001111)": chart["1002"],
    "建设银行储蓄卡(1111)": chart["1002"],
    "中国银行储蓄卡(3333)": chart["1008"],
    "支付宝余额": chart["1006"],
  }
  without_wallet = {k: v for k, v in methods.items() if k != "支付宝余额"}
  for change, expected in (
    (methods, methods),
    ({"支付宝余额": None}, without_wallet),
    (methods, methods),
  ):
    saved = await rest(
      "PATCH", bills + "payment-methods", {"methods": change}, key=uuid4().hex
    )
    assert saved["methods"] == expected

  args = {
    "start": "2031-06-01",
    "end": "2031-06-30",
    "status": "all",
    "detail": True,
    "group_by": "source",
    "offset": 0,
    "limit": 30,
    "rules": [{"title_contains": "午餐", "account": chart["5001"]}],
    "overrides": {},
    "matches": {},
    "separate_from": {},
    "independent": [],
    "ignore": [],
    "restore": [],
    "funding_accounts": {},
    "resolutions": [],
    "transfer_accounts": {},
    "default_expense": chart["5001"],
    "default_income": chart["4003"],
    "fee_account": chart["5009"],
  }
  assert args.keys() <= schema["components"]["schemas"]["PreviewBody"]["properties"].keys()
  page = await preview(args)
  assert page["rows"] and len(page["token"]) == 64 and page["methods"] == methods
  items = [item for row in page["rows"] for item in row["items"]]

  def pair(name):
    (group,) = [
      row["items"] for row in page["rows"] if any(i["name"] == name for i in row["items"])
    ]
    ids = {item["source"]: item["id"] for item in group}
    return ids["alipay"], ids["ccb"]

  lunch, debit = pair("示例午餐")
  package, other = pair("示例套餐")
  transfer = next(
    x["id"] for x in items if x["source"] == "ccb" and x["kind"] == "转账支取"
  )
  by_name = {x["name"]: x["id"] for x in items}
  market = by_name["示例超市订单"]
  decisions = {
    **args,
    "overrides": {lunch: chart["5001"]},
    "matches": {debit: lunch},
    "separate_from": {package: [other]},
    "independent": [market],
    "ignore": [by_name["示例键盘"]],
    "restore": [by_name["示例拉链"]],
    "funding_accounts": {market: chart["1008"]},
    "resolutions": [
      {
        "source": "ccb",
        "title_contains": "张示例",
        "decision": "independent",
        "funding_account": chart["1004"],
      }
    ],
    "transfer_accounts": {transfer: chart["1004"]},
  }
  http = await preview(decisions)
  program = await accounting.query("accounting_bill_preview", book=book, **decisions)
  assert json.loads(json.dumps(program)) == http

  selected = {**args, "rows": [lunch], "overrides": {lunch: chart["5001"]}}
  review = await preview(selected)
  (row,) = review["rows"]
  assert row["status"] == "ready", row
  stale = await rest(
    "POST", bills + "generate", {**selected, "token": page["token"]}, status=409
  )
  assert stale["issues"][0]["field"] == "token"
  generated = await generate(selected, review)
  (draft,) = generated["drafts"]
  assert generated["linked"] == [] and "posted" not in generated
  tx = draft["id"]
  (before,) = (await preview(selected))["rows"]
  assert (before["status"], before["voucher"]) == ("draft", tx)
  posted = await rest(
    "POST", bills + "post", {"vouchers": [tx], "limit": 300}, key=uuid4().hex
  )
  assert posted == {"posted": 1, "remaining": 0, "first": tx, "last": tx}
  (after,) = (await preview(selected))["rows"]
  assert (after["status"], after["voucher"]) == ("posted", tx)

  summary_args = {k: v for k, v in args.items() if k != "detail"}
  summary = await preview(summary_args)
  assert len(summary["token"]) == 64 and "rows" not in summary
  assert summary["summary"]["statuses"]["groups"]

  purchase = {**args, "rows": [market]}
  review = await preview(purchase)
  assert review["rows"][0]["status"] == "ready"
  posted = await generate(purchase, review, post=True)
  assert len(posted["drafts"]) == posted["posted"] == 1
  batch = await generate(summary_args, await preview(summary_args), batch_size=1)
  assert batch["generated"] == 1 and batch["posted"] == 0 and "next_token" in batch
