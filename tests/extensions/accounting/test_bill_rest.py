"""REST personal bill acceptance using fictional exports."""

import json
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from app.middleware import create_peer_jwt
from app.settings import settings
from tests.extension_program.harness import serve_extension

SAMPLES = Path(__file__).parent / "fixtures" / "bills"
ALIPAY = "alipay_sample.csv"


def _fixture(name: str) -> bytes:
  return (SAMPLES / name).read_bytes()


async def _upload_file(name: str, raw: bytes) -> int:
  from run import core_router

  application = FastAPI()
  application.include_router(core_router)
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  async with httpx.AsyncClient(
    transport=httpx.ASGITransport(app=application), base_url="http://core.test"
  ) as client:
    response = await client.post(
      "/files", params={"filename": name}, content=raw, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.database
def test_bill_rest_full_flow_and_contract(async_runner, monkeypatch):
  async def journey():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await exercise(mcp)

  async_runner.run(journey())


async def exercise(mcp):
  mcp.grant(write=True)
  token = create_peer_jwt(settings.jwt_secret)

  async def rest(method, path, body=None, *, status=200, key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if key:
      headers["Idempotency-Key"] = key
    response = await mcp.browser.request(
      method,
      f"{mcp.origin}/accounting{path}",
      json=body,
      headers=headers,
    )
    assert response.status_code == status, response.text
    return response.json()

  schema_response = await mcp.browser.get(f"{mcp.origin}/openapi.json")
  assert schema_response.status_code == 200
  schema = schema_response.json()
  operations = {
    "/accounting/books/{book}/bills/import": "post",
    "/accounting/books/{book}/bills/payment-methods": "patch",
    "/accounting/books/{book}/bills/preview": "post",
    "/accounting/books/{book}/bills/generate": "post",
    "/accounting/books/{book}/bills/post": "post",
  }
  for path, method in operations.items():
    operation = schema["paths"][path][method]
    assert operation["requestBody"]["content"]["application/json"]["schema"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"]
  preview_schema = schema["components"]["schemas"]["PreviewBody"]["properties"]
  assert {
    "rules",
    "overrides",
    "matches",
    "separate_from",
    "independent",
    "ignore",
    "resolutions",
    "transfer_accounts",
    "funding_accounts",
  } <= preview_schema.keys()

  book = (
    await rest(
      "POST",
      "/books",
      {
        "name": f"REST 账单验收 {uuid4()}",
        "entity": "REST 账单验收",
        "base_currency": {"code": "CNY"},
        "template": "personal-cn",
      },
      key=uuid4().hex,
    )
  )["id"]
  base = f"/books/{book}"
  chart = {
    row["code"]: row["id"] for row in await rest("GET", base + "/accounts?tree=false")
  }
  file_id = await _upload_file(f"虚构支付宝账单-{uuid4().hex}.csv", _fixture(ALIPAY))
  bank_file_id = await _upload_file(
    f"虚构建行账单-{uuid4().hex}.xls", _fixture("ccb_account_a_sample.xls")
  )

  unauthenticated = await mcp.browser.post(
    f"{mcp.origin}/accounting{base}/bills/import", json={"file": file_id}
  )
  assert unauthenticated.status_code == 401
  missing = await rest("POST", "/books/2147483647/bills/preview", {}, status=404)
  assert missing["issues"][0]["field"] == "book"
  inconsistent = await rest(
    "POST",
    base + "/bills/preview",
    {"start": "2031-06-30", "end": "2031-06-01"},
    status=422,
  )
  assert inconsistent["issues"][0]["field"] == "start"

  import_key = uuid4().hex
  imported = await rest("POST", base + "/bills/import", {"file": file_id}, key=import_key)
  assert imported["added"] == 10 and imported["duplicates"] == 0
  assert imported["file"] == file_id and imported["unmapped"]
  replayed = await rest("POST", base + "/bills/import", {"file": file_id}, key=import_key)
  assert replayed == imported
  repeated = await rest("POST", base + "/bills/import", {"file": file_id}, key=uuid4().hex)
  assert repeated["added"] == 0 and repeated["duplicates"] == 10
  assert repeated["count"] == 10
  bank_import = await rest(
    "POST", base + "/bills/import", {"file": bank_file_id}, key=uuid4().hex
  )
  assert bank_import["added"] == 15 and bank_import["duplicates"] == 0

  methods = {
    "建行账户(6200000000000001111)": chart["1002"],
    "建设银行储蓄卡(1111)": chart["1002"],
    "中国银行储蓄卡(3333)": chart["1008"],
    "支付宝余额": chart["1006"],
  }
  saved = await rest(
    "PATCH", base + "/bills/payment-methods", {"methods": methods}, key=uuid4().hex
  )
  assert saved["methods"] == methods
  removed = await rest(
    "PATCH",
    base + "/bills/payment-methods",
    {"methods": {"支付宝余额": None}},
    key=uuid4().hex,
  )
  assert "支付宝余额" not in removed["methods"]
  saved = await rest(
    "PATCH", base + "/bills/payment-methods", {"methods": methods}, key=uuid4().hex
  )
  assert saved["methods"] == methods

  preview_args = {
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
  page = await rest("POST", base + "/bills/preview", preview_args)
  assert page["rows"] and len(page["token"]) == 64
  assert page["methods"] == methods

  def item_named(name, source=None):
    return next(
      item
      for row in page["rows"]
      for item in row["items"]
      if item["name"] == name and (source is None or item["source"] == source)
    )

  target_group = next(
    row for row in page["rows"] if any(item["name"] == "示例午餐" for item in row["items"])
  )
  target = next(item for item in target_group["items"] if item["source"] == "alipay")
  lunch_bank = next(item for item in target_group["items"] if item["source"] == "ccb")
  package_group = next(
    row for row in page["rows"] if any(item["name"] == "示例套餐" for item in row["items"])
  )
  package = next(item for item in package_group["items"] if item["source"] == "alipay")
  package_bank = next(item for item in package_group["items"] if item["source"] == "ccb")
  transfer = next(
    item
    for row in page["rows"]
    for item in row["items"]
    if item["source"] == "ccb" and item["kind"] == "转账支取"
  )
  supermarket = item_named("示例超市订单")
  closed = item_named("示例键盘")
  zipper = item_named("示例拉链")

  complex_args = {
    **preview_args,
    "overrides": {target["id"]: chart["5001"]},
    "matches": {lunch_bank["id"]: target["id"]},
    "separate_from": {package["id"]: [package_bank["id"]]},
    "independent": [supermarket["id"]],
    "ignore": [closed["id"]],
    "restore": [zipper["id"]],
    "funding_accounts": {supermarket["id"]: chart["1008"]},
    "resolutions": [
      {
        "source": "ccb",
        "title_contains": "张示例",
        "decision": "independent",
        "funding_account": chart["1004"],
      }
    ],
    "transfer_accounts": {transfer["id"]: chart["1004"]},
  }
  rest_complex = await rest("POST", base + "/bills/preview", complex_args)
  mcp_args = {"book": book, **complex_args}
  mcp_complex = await mcp.query(f"accounting_bill_preview({mcp_args!r})")
  assert json.loads(json.dumps(mcp_complex)) == rest_complex

  review_args = {
    **preview_args,
    "rows": [target["id"]],
    "overrides": {target["id"]: chart["5001"]},
  }
  review = await rest("POST", base + "/bills/preview", review_args)
  (row,) = review["rows"]
  assert row["status"] == "ready", row

  stale = await rest(
    "POST",
    base + "/bills/generate",
    {**review_args, "token": page["token"]},
    status=409,
  )
  assert stale["issues"][0]["field"] == "token"
  generated = await rest(
    "POST",
    base + "/bills/generate",
    {**review_args, "token": review["token"]},
    key=uuid4().hex,
  )
  assert len(generated["drafts"]) == 1 and generated["linked"] == []
  assert "posted" not in generated
  tx = generated["drafts"][0]["id"]

  as_draft = await rest("POST", base + "/bills/preview", review_args)
  assert as_draft["rows"][0]["status"] == "draft"
  assert as_draft["rows"][0]["voucher"] == tx
  posted = await rest(
    "POST", base + "/bills/post", {"vouchers": [tx], "limit": 300}, key=uuid4().hex
  )
  assert posted == {"posted": 1, "remaining": 0, "first": tx, "last": tx}

  after = await rest("POST", base + "/bills/preview", review_args)
  assert after["rows"][0]["status"] == "posted"
  assert after["rows"][0]["voucher"] == tx
  summary_args = {
    key: value for key, value in preview_args.items() if key not in {"detail", "rows"}
  }
  summary = await rest("POST", base + "/bills/preview", summary_args)
  assert len(summary["token"]) == 64 and "rows" not in summary
  assert summary["summary"]["statuses"]["groups"]

  post_review_args = {**preview_args, "rows": [supermarket["id"]]}
  post_review = await rest("POST", base + "/bills/preview", post_review_args)
  assert post_review["rows"][0]["status"] == "ready"
  generated_posted = await rest(
    "POST",
    base + "/bills/generate",
    {**post_review_args, "token": post_review["token"], "post": True},
    key=uuid4().hex,
  )
  assert len(generated_posted["drafts"]) == 1
  assert generated_posted["posted"] == 1

  batch_preview = await rest("POST", base + "/bills/preview", summary_args)
  batch = await rest(
    "POST",
    base + "/bills/generate",
    {**summary_args, "token": batch_preview["token"], "batch_size": 1},
    key=uuid4().hex,
  )
  assert batch["generated"] == 1 and batch["posted"] == 0
  assert "next_token" in batch
