"""Personal bill format and reconciliation acceptance using fictional exports."""

import asyncio
import base64
import json
import csv
import os
import re
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO, StringIO

import pytest
from pyzipper import WZ_AES, AESZipFile

from app.business.sink.contracts import ResolverMethodCall
from app.business.sink.projection import resource_info
from extensions.accounting.bill_formats import (
  BillError,
  BillRow,
  CCB_CORPORATE,
  parse_statement,
)
from extensions.accounting.bill_matching import (
  Group,
  Item,
  flow,
  reconcile,
  bank_accounts,
  manual_groups,
)
from extensions.accounting.graph import Graph, content, row_id
from extensions.mail.resolver import MailMimePartResolver
from extensions.mail.schema import CanonicalMimePart
from inkcre_core.business.info_base.files import store_file
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from tests.asgi import peer_headers, router_client
from tests.extension_program.harness import ACTION, ProgramClient
from tests.extensions.accounting.bill_samples import (
  ALIPAY,
  BANK_A,
  BANK_B,
  BILLS,
  MEITUAN,
  WECHAT,
  row as sample,
  rows as _rows,
)
from tests.sql_trace import record_sql


@pytest.fixture
def mcp(accounting: ProgramClient) -> ProgramClient:
  accounting.grant(write=True)
  return accounting


async def _chart(mcp: ProgramClient, book: int) -> dict[str, int]:
  rows = await mcp.query("accounting_accounts", book=book)
  return {row["code"]: row["id"] for row in rows}


async def _personal_book(mcp: ProgramClient, name: str) -> tuple[int, dict[str, int]]:
  result = await mcp.action("accounting_create_personal_book", name=name)
  book = result["id"]
  return book, await _chart(mcp, book)


def _corporate_detail(  # noqa: PLR0913
  account, reference, day, debit, credit, balance, *, peer="", note=""
):
  return [
    account,
    "虚构企业",
    f"{day} 12:30:00",
    debit,
    credit,
    balance,
    "人民币元",
    "虚构交易对象",
    peer,
    "",
    day,
    "示例交易",
    note,
    reference,
    *([""] * 24),
  ]


def _corporate_file(rows, start, end):
  buf = StringIO(newline="")
  writer = csv.writer(buf, quoting=csv.QUOTE_ALL)
  writer.writerow(CCB_CORPORATE)
  writer.writerows(rows)
  debit = [Decimal(row[3]) for row in rows if Decimal(row[3])]
  credit = [Decimal(row[4]) for row in rows if Decimal(row[4])]
  writer.writerow(
    [
      f"本次查询时间:{start}-{end}",
      f"借方发生额:{sum(debit):.2f}",
      f"借方交易笔数:{len(debit)}",
      f"贷方发生额:{sum(credit):.2f}",
      f"贷方交易笔数:{len(credit)}",
    ]
  )
  return buf.getvalue().encode()


def test_corporate_statement_totals_period_and_stable_keys():
  detail = [
    _corporate_detail("00001", "49-AB1", "20251231", "5.00", "0.00", "95.00"),
    _corporate_detail("00001", "50-AB2", "20260101", "5.00", "0.00", "90.00"),
    _corporate_detail("00001", "51-null", "20260202", "0.00", "0.02", "90.02"),
    _corporate_detail(
      "00001", "52-AB4", "20260202", "0.01", "0.00", "90.01", note='示例套餐"收取"年费'
    ),
  ]
  raw = _corporate_file(detail, "20250101", "20261230")
  # The real exporter writes literal unescaped double quotes in a remark field.
  raw = raw.replace('示例套餐""收取""年费'.encode(), '示例套餐"收取"年费'.encode())
  statement = parse_statement(raw)
  assert statement.format == "ccb_corporate_txt"
  assert statement.bank_account == "00001"
  assert (statement.start, statement.end) == ("2025-01-01", "2026-12-30")
  assert [row.corporate_reference for row in statement.rows] == [
    "49-AB1",
    "50-AB2",
    "51-null",
    "52-AB4",
  ]
  assert statement.rows[-1].note == '示例套餐"收取"年费'
  assert statement.opening_balance == "100.00" and statement.closing_balance == "90.01"
  overlap = parse_statement(_corporate_file(detail[1:], "20260101", "20261230"))
  assert overlap.rows == statement.rows[1:]
  assert len({row.key for row in statement.rows}) == 4
  empty = parse_statement(_corporate_file([], "20261201", "20261230"))
  assert empty.bank_account == "" and not empty.rows
  assert empty.opening_balance is None and empty.closing_balance is None
  assert (empty.start, empty.end) == ("2026-12-01", "2026-12-30")

  for original, replacement, error in [
    ('"90.00"', '"90.01"', "余额链"),
    ("借方交易笔数:3", "借方交易笔数:2", "借方交易笔数"),
    ("20251231 12:30:00", "20251331 12:30:00", "日期"),
    ('"人民币元"', '"美元"', "币种"),
    ('"5.00"', '"5.00x"', "金额格式"),
  ]:
    with pytest.raises(BillError, match=error):
      parse_statement(raw.replace(original.encode(), replacement.encode(), 1))
  with pytest.raises(BillError):
    parse_statement(raw.replace('"虚构企业"'.encode(), '"虚构"企业"'.encode(), 1))
  with pytest.raises(BillError):
    parse_statement(raw[: raw.rfind(b",")])


def test_corporate_export_with_more_than_5000_rows():
  details = [
    _corporate_detail("00001", f"{n}-null", "20260101", "0.00", "1.00", f"{n}.00")
    for n in range(1, 5002)
  ]
  statement = parse_statement(_corporate_file(details, "20260101", "20260131"))
  assert len(statement.rows) == 5001
  assert statement.opening_balance == "0.00" and statement.closing_balance == "5001.00"


@pytest.mark.database
async def test_large_corporate_import_uses_core_file_bound(mcp):
  details = [
    _corporate_detail("00001", f"{n}-null", "20260101", "0.00", "1.00", f"{n}.00")
    for n in range(1, 5002)
  ]
  async with graph_uow() as uow:
    file = await store_file(
      uow,
      _corporate_file(details, "20260101", "20260131"),
      "大片虚构账单.txt",
      "text/plain",
    )
  args = await _review_book(mcp, {"建行账户(00001)": "1002"})
  request = {"book": args["book"], "file": file.id}
  receipt = await mcp.action(f"accounting_bill_import({request!r})")
  assert receipt["added"] == 5001 and receipt["closing_balance"] == "5001.00"
  summary = await _review_preview(mcp, {**args, "detail": False})
  assert summary["total"] == 5001


@pytest.mark.database
async def test_corporate_files_coverage_and_split_matches(mcp):
  outgoing = [
    _corporate_detail(
      "00001", "50-AB1", "20260201", "10.00", "0.00", "90.00", peer="00002"
    ),
    _corporate_detail(
      "00001", "51-AB2", "20260202", "20.00", "0.00", "70.00", peer="00002"
    ),
  ]
  incoming = [
    _corporate_detail(
      "00002", "10-AB1", "20260203", "0.00", "30.00", "30.00", peer="00001"
    ),
  ]
  args = await _review_book(mcp, {"建行账户(00001)": "1002", "建行账户(00002)": "1003"})
  book = args["book"]
  async with graph_uow() as uow:
    files = [
      await store_file(uow, raw, f"示例{index}.txt", "text/plain")
      for index, raw in enumerate(
        [
          _corporate_file(outgoing, "20260101", "20260331"),
          _corporate_file(outgoing[1:], "20260202", "20260630"),
          _corporate_file(incoming, "20260101", "20260331"),
          _corporate_file([], "20260701", "20261230"),
        ]
      )
    ]
  inspect_args = {"book": book, "file": files[0].id, "expected_start": "2026-01-15"}
  inspected = await mcp.query(f"accounting_bill_inspect({inspect_args!r})")
  assert inspected["first_transaction_date"] == "2026-02-01" and inspected["warnings"]
  assert not (await _review_preview(mcp, args))["rows"]

  for file, added, duplicates in zip(files[:3], (2, 0, 1), (0, 1, 0), strict=True):
    receipt = await mcp.action(
      f"accounting_bill_import({{'book': {book}, 'file': {file.id}}})"
    )
    assert (receipt["added"], receipt["duplicates"]) == (added, duplicates)
  repeated = await mcp.action(
    f"accounting_bill_import({{'book': {book}, 'file': {files[0].id}}})"
  )
  assert repeated["added"] == 0 and repeated["duplicates"] == 2
  empty_args: dict[str, object] = {"book": book, "file": files[3].id}
  await mcp.action(f"accounting_bill_import({empty_args!r})", error=True)
  empty_args["bank_account"] = "00001"
  empty = await mcp.action(f"accounting_bill_import({empty_args!r})")
  assert empty["bank_account_source"] == "provided" and empty["opening_balance"] is None

  window = {"book": book, "start": "2026-01-01", "end": "2026-12-31"}
  coverage = await mcp.query(f"accounting_bill_coverage({window!r})")
  first, second = coverage["accounts"]
  assert first["covered"] == [{"start": "2026-01-01", "end": "2026-12-30"}]
  assert first["gaps"] == [{"start": "2026-12-31", "end": "2026-12-31"}]
  assert second["gaps"] == [{"start": "2026-04-01", "end": "2026-12-31"}]
  # An identical empty export can be explicitly assigned to another account.
  empty_args["bank_account"] = "00002"
  other_empty = await mcp.action(f"accounting_bill_import({empty_args!r})")
  assert other_empty["bank_account"] == "00002"
  empty_args.pop("bank_account")
  await mcp.action(f"accounting_bill_import({empty_args!r})", error=True)

  page = await _review_preview(mcp, args)
  ids = {
    item["corporate_reference"]: item["id"] for row in page["rows"] for item in row["items"]
  }
  one = ids["10-AB1"]
  two = [ids["50-AB1"], ids["51-AB2"]]
  for matches in ({one: two}, {identity: one for identity in two}):
    selected = {**args, "matches": matches}
    (group,) = (await _review_preview(mcp, selected))["rows"]
    assert group["status"] == "ready"
    assert "对应流水交易日期不同" in group["inferred"]
    assert {item["id"] for item in group["items"]} == {one, *two}
    assert sorted(line["value"] for line in group["proposal"]["lines"]) == [
      "30.00",
      "30.00",
    ]
  selected = {**args, "matches": {one: two}}
  (draft,) = (await _review_generate(mcp, selected, await _review_preview(mcp, selected)))[
    "drafts"
  ]
  assert set(draft["evidence"]) == {one, *two}
  (reviewed,) = (await _review_preview(mcp, args))["rows"]
  assert reviewed["status"] == "draft" and reviewed["voucher"] == draft["id"]

  # After undo the two partial debits fall on separate pages. Committing
  # either debit must withdraw the whole match without duplicating the draft.
  undo = {**args, "restore": [two[0]], "rows": [two[1]]}
  await _review_generate(mcp, undo)
  assert len((await _review_preview(mcp, args))["rows"]) > 1
  assert not (await _review_generate(mcp, selected))["drafts"]
  (restored,) = (await _review_preview(mcp, args))["rows"]
  assert restored["voucher"] == draft["id"]


def test_formats_validate_before_reconciling():
  statements = [
    parse_statement(name.read_bytes()) for name in (WECHAT, ALIPAY, MEITUAN, BANK_A, BANK_B)
  ]
  assert [len(statement.rows) for statement in statements] == [11, 10, 8, 15, 5]
  rows = [row for statement in statements for row in statement.rows]
  items = [Item(index, row) for index, row in enumerate(rows, 1)]
  coverage = [(s.bank_account, s.start, s.end) for s in statements if s.bank_account]
  groups = reconcile(items, {}, coverage)
  assert reconcile(list(reversed(items)), {}, coverage[::-1]) == groups

  (combined,) = [group for group in groups if "合并扣款" in group.inferred]
  assert {row.row.name for row in combined.primary} == {"示例背带", "示例扣件"}
  assert combined.bank[0].row.value == Decimal("12.50")

  (transfer,) = [
    group for group in groups if group.bank and group.primary[0].row.source == "ccb"
  ]
  assert transfer.primary[0].row.value == transfer.bank[0].row.value == Decimal("100")
  assert transfer.primary[0].row.bank_peer == transfer.bank[0].row.bank_account
  # Two debits and two credits do not prove which transfer belongs to which pair.
  copies = [
    Item(len(rows) + i.id, replace(i.row, number=f"another-{i.id}")) for i in transfer.items
  ]
  repeated = reconcile(transfer.items + copies, {}, coverage)
  assert len(repeated) == 4 and all(group.pending for group in repeated)
  assert len([group for group in groups if group.details]) == 6
  assert len([group for group in groups if group.pending == "无资金变动"]) == 1
  (refund,) = [group for group in groups if group.primary[0].row.status == "退款成功"]
  assert refund.bank[0].row.direction == "收入"
  (charged,) = [
    group
    for group in groups
    if group.primary[0].row.status == "交易关闭"
    and group.primary[0].row.direction == "支出"
  ]
  assert charged.bank[0].row.direction == "支出"

  unknown = (
    ALIPAY.read_bytes()
    .decode("gb18030")
    .replace("等待确认收货", "未知状态")
    .encode("gb18030")
  )
  with pytest.raises(BillError, match="未知状态"):
    parse_statement(unknown)
  wrong_total = ALIPAY.read_bytes().replace(b"7.50", b"7.51", 1)
  with pytest.raises(BillError, match="支出金额不符"):
    parse_statement(wrong_total)


def test_manual_group_can_be_reconciled_twice_with_merchant_details():
  statements = [
    parse_statement(name.read_bytes()) for name in (WECHAT, ALIPAY, MEITUAN, BANK_A, BANK_B)
  ]
  rows = [row for statement in statements for row in statement.rows]
  items = [Item(index, row) for index, row in enumerate(rows, 1)]
  coverage = [(s.bank_account, s.start, s.end) for s in statements if s.bank_account]
  matched = next(
    group
    for group in reconcile(items, {}, coverage)
    if group.details
    and len(group.primary) == len(group.bank) == 1
    and group.primary[0].row.source != "ccb"
  )
  pairs = {(matched.bank[0].id, matched.primary[0].id)}
  explicit = manual_groups(
    {item.id: item for item in items}, pairs, {}, {}, bank_accounts(coverage, {})
  )
  first = reconcile(items, {}, coverage, matches=explicit)
  second = reconcile(items, {}, coverage, matches=explicit)
  assert first == second
  assert not explicit[0].details
  reviewed = next(group for group in first if matched.primary[0] in group.primary)
  assert reviewed.details == matched.details


def test_bank_balance_chain_and_alipay_partial_refund():
  bank = BANK_A.read_bytes().replace(b"5,987.66", b"5,987.67", 1)
  with pytest.raises(BillError, match="余额链不符"):
    parse_statement(bank)
  alipay = ALIPAY.read_bytes().decode("gb18030")
  amended = (
    alipay.replace("支出：7笔 77.64元", "支出：7笔 92.64元")
    .replace("不计收支：3笔 174.00元", "不计收支：3笔 159.00元")
    .replace("退款-示例拉链,不计收支,25.00", "退款-示例拉链,不计收支,10.00")
    .replace(",交易关闭,", ",交易成功,", 1)
  )
  statement = parse_statement(amended.encode("gb18030"))
  (refund,) = [row for row in statement.rows if row.status == "退款成功"]
  assert refund.value == Decimal("10")


@pytest.mark.parametrize("count", [2, 1750])
def test_same_day_same_amount_requires_balanced_multiplicity(count):
  platform = sample(WECHAT, "商户消费", "15.00")
  bank = sample(BANK_A, "消费", "15.00")
  assert platform.value == bank.value and platform.day == bank.day
  rows = [
    Item(index + start, replace(row, number=f"虚构-{index}"))
    for start, row in ((1, platform), (1 + count, bank))
    for index in range(count)
  ]
  groups = reconcile(rows, {}, [])
  assert len(groups) == count
  assert all(g.inferred == {"同日同额多候选"} and len(g.bank) == 1 for g in groups)
  assert not any(g.bank for g in reconcile(rows[:-1], {}, []))


def _aes_zip() -> bytes:
  data = BytesIO()
  with AESZipFile(data, "w", encryption=WZ_AES) as archive:
    archive.setpassword(b"fictional-zip-password")
    archive.writestr("文件夹/微信明细.xlsx", WECHAT.read_bytes())
    archive.writestr("文件夹/建行明细.xls", BANK_A.read_bytes())
  return data.getvalue()


def test_aes_zip_and_limits():
  from zipfile import ZipFile

  from inkcre_core.business.info_base.files import MAX_ZIP_MEMBERS, FileError, unzip

  with pytest.raises(FileError, match="required") as missing:
    unzip(_aes_zip(), None)
  assert missing.value.reason == "password_required"
  with pytest.raises(FileError, match="Incorrect ZIP password") as incorrect:
    unzip(_aes_zip(), b"fictional-wrong-password")
  assert incorrect.value.reason == "incorrect_password"
  assert [item.name for item in unzip(_aes_zip(), b"fictional-zip-password")] == [
    "微信明细.xlsx",
    "建行明细.xls",
  ]
  classic = unzip((BILLS / "classic.zip").read_bytes(), b"fictional-classic-password")
  assert [(item.name, item.data) for item in classic] == [
    ("fictional.txt", b"fictional bank export\n")
  ]
  data = BytesIO()
  with ZipFile(data, "w") as archive:
    for i in range(MAX_ZIP_MEMBERS + 1):
      archive.writestr(f"{i}.csv", "")
  with pytest.raises(FileError, match="128 members"):
    unzip(data.getvalue(), None)

  legacy = BytesIO()
  with ZipFile(legacy, "w") as archive:
    archive.writestr("original.txt", b"fictional")
  gb18030_name = legacy.getvalue().replace(
    b"original.txt", "虚构文件.txt".encode("gb18030")
  )
  assert unzip(gb18030_name, None)[0].name == "虚构文件.txt"


def _meituan_overlap() -> bytes:
  text = MEITUAN.read_bytes().decode("utf-8-sig")
  preface, header_and_rows = text.split("交易创建时间,", 1)
  header, *rows = header_and_rows.splitlines()
  preface = re.sub(r"共：\d+笔记录", "共：1笔记录", preface)
  preface = re.sub(r"支出：.*", "支出：1笔 1.50元", preface)
  preface = re.sub(r"收入：.*", "收入：0笔 0.00元", preface)
  # The last record in the first statement is repeated at the new export boundary.
  return (preface + "交易创建时间," + header + "\r\n" + rows[-1] + "\r\n").encode(
    "utf-8-sig"
  )


@pytest.fixture
def mail_mcp(accounting: ProgramClient, monkeypatch) -> ProgramClient:
  monkeypatch.setattr(ResolverManager, "RESOLVER_CLS", ResolverManager.RESOLVER_CLS.copy())
  ResolverManager.register_resolver(MailMimePartResolver)
  return accounting


async def _upload_alipay():
  from run import core_router

  raw = ALIPAY.read_bytes()
  name = "虚构支付宝账单.csv"
  headers = peer_headers()
  async with router_client(core_router) as rest:
    params = {"filename": name}
    denied = await rest.post("/files", params=params, content=raw)
    assert denied.status_code == 401
    first, retry = await asyncio.gather(
      *(rest.post("/files", params=params, content=raw, headers=headers) for _ in range(2))
    )
    assert first.status_code == retry.status_code == 200, (first.text, retry.text)
    assert first.json()["id"] == retry.json()["id"]
    assert {first.json()["reused"], retry.json()["reused"]} == {True, False}
    assert first.json()["filename"] == name
    assert first.json()["media_type"] == "text/csv"
    assert first.json()["size"] == len(raw)
    renamed = await rest.post(
      "/files", params={"filename": "另一名称.csv"}, content=raw, headers=headers
    )
    assert renamed.status_code == 200 and renamed.json()["id"] != first.json()["id"]
  return first.json()["id"]


@pytest.mark.database
async def test_zip_bills_to_posted_vouchers(mail_mcp, caplog, monkeypatch):
  mcp = mail_mcp
  query, action = mcp.query, mcp.action
  password = "fictional-zip-password"  # noqa: S105
  incorrect = "fictional-incorrect-no-echo"
  mcp.sink.update_config(
    {
      "pat": mcp.sink.config.pat,
      "extensions": {"inkcre/core": {"write": True}, "inkcre/accounting": {"write": True}},
    }
  )
  declarations = await query('help("core")')
  assert "core_extract_zip" in declarations and "password field" in declarations
  assert "accounting_bill_preview" in await query('help("accounting")')

  assert await query("accounting_books()") == await query("accounting_books({})")
  invalid = await query("accounting_accounts()", error=True)
  assert "book: Field required" in invalid["message"]
  assert "Bindings" not in invalid["message"]
  alipay = await _upload_alipay()
  async with graph_uow() as graph:
    attachment_form = BlockForm(
      resolver="extensions.mail.mime_part.v1",
      content=CanonicalMimePart(
        filename="示例加密文件.zip", media_type="application/zip"
      ).model_dump_json(),
    )
    attachment = await graph.blocks.create(attachment_form)
    ambiguous = await graph.blocks.create(attachment_form)
    bill_attachment = await graph.blocks.create(attachment_form)
    archive_bytes = _aes_zip()
    archive = await store_file(graph, archive_bytes, "示例加密文件.zip")
    meituan = await store_file(graph, MEITUAN.read_bytes(), "随意命名.data")
    bank_b = await store_file(graph, BANK_B.read_bytes(), "随意命名.data")
    overlap = await store_file(graph, _meituan_overlap(), "相邻美团账单.csv")
    broken = await store_file(
      graph, ALIPAY.read_bytes().replace(b"7.50", b"7.51", 1), "false.xlsx"
    )
  assert attachment.id and ambiguous.id and archive.id and broken.id and bill_attachment.id
  script = f'core_extract_zip({{"file": {attachment.id}}})'
  unfetched = await action(script, error=True)
  fetches = []

  async def fetch(part, root):
    fetches.append(part.block_id)
    async with graph_uow() as graph:
      await graph.relations.create(part.block_id, archive.id, "content")
    return archive

  monkeypatch.setattr(MailMimePartResolver, "_materialize", fetch)
  payload, _ = json.JSONDecoder().raw_decode(
    unfetched["message"].split("invoke_resolver_methods with ", 1)[1]
  )
  # Even a method URI containing an explicit request must only read saved content.
  call = ResolverMethodCall.model_validate(payload["calls"][0])
  uri = resource_info(call)[0] + "/text/root"
  await mcp.client.read_resource(uri)
  saved = await mcp.client.call_tool("read_blocks", {"blocks": [attachment.id]})
  assert saved.structured_content["results"][0]["content"]["content"] is None
  assert not fetches
  acquired = await mcp.client.call_tool("invoke_resolver_methods", payload)
  result = acquired.structured_content["results"][0]["result"]
  assert result["content"]["block"]["id"] == archive.id
  assert fetches == [attachment.id]
  async with graph_uow() as graph:
    await graph.relations.create(bill_attachment.id, alipay, "content")
    await graph.relations.create(ambiguous.id, archive.id, "content")
    await graph.relations.create(ambiguous.id, broken.id, "content")
  multiple = await action("core_extract_zip", file=ambiguous.id, error=True)
  assert "multiple files" in multiple["message"]
  assert all(str(i) in multiple["message"] for i in (archive.id, broken.id))
  read = await mcp.client.call_tool("read_blocks", {"blocks": [attachment.id, archive.id]})
  assert not read.is_error and read.structured_content is not None
  assert [item.type for item in read.content] == ["text"]
  attachment_read, file_read = read.structured_content["results"]
  assert attachment_read["content"]["content"]["block"]["id"] == archive.id
  assert file_read["file_metadata"]["filename"] == "示例加密文件.zip"
  uri = file_read["content"]["content"]["resource"]
  resource = await mcp.client.read_resource(uri)
  assert base64.b64decode(resource.contents[0].model_dump()["blob"]) == archive_bytes

  assert "unavailable" in (await query(script, error=True))["message"]
  missing = await action(script, error=True)
  assert "required" in missing["message"]
  bad = await mcp._call(
    ACTION, {"script": script, "summary": "解压", "password": incorrect}, True
  )
  assert "Incorrect ZIP password" in bad["message"] and incorrect not in repr(bad)
  invalid = await mcp._call(
    ACTION, {"script": script, "summary": "", "password": incorrect}, True
  )
  assert incorrect not in repr(invalid)
  extraction = await mcp._call(
    ACTION, {"script": script, "summary": "解压", "password": password}, False
  )
  assert extraction["complete"]
  members = extraction["files"]
  assert [row["filename"] for row in members] == ["微信明细.xlsx", "建行明细.xls"]
  assert await action("core_extract_zip", file=archive.id) == extraction
  async with graph_uow() as graph:
    assert await graph.blocks.delete(members[1]["id"])
  incomplete = await action(script)
  assert not incomplete["complete"] and incomplete["missing"] == 1
  assert incomplete["files"] == members[:1] and "required" in incomplete["reason"]
  repaired = await mcp._call(
    ACTION, {"script": script, "summary": "补解", "password": password}, False
  )
  assert repaired["complete"] and repaired["missing"] == 0
  assert repaired["files"][0] == members[0]
  assert repaired["files"][1]["id"] != members[1]["id"]
  members = repaired["files"]
  assert password not in caplog.text and incorrect not in caplog.text

  async def prepare_book(name, files):
    book, chart = await _personal_book(mcp, name)
    reports = [
      await action("accounting_bill_import", book=book, file=identity) for identity in files
    ]
    accounts = {
      method.removesuffix(")")[-4:]: method
      for report in reports
      for method in report["methods"]
      if method.startswith("建行账户(")
    }
    codes = {
      accounts["1111"]: "1002",
      accounts["2222"]: "1003",
      "建设银行储蓄卡(1111)": "1002",
      "建设银行储蓄卡(2222)": "1003",
      "中国银行储蓄卡(3333)": "1008",
      "零钱": "1004",
      "支付宝余额": "1006",
      "美团月付": "2002",
    }
    mapping = {method: chart[code] for method, code in codes.items()}
    await action("accounting_bill_map", book=book, methods=mapping)
    return book, chart, reports

  files = [members[0]["id"], members[1]["id"], bill_attachment.id, meituan.id, bank_b.id]
  book, chart, reports = await prepare_book("虚构账簿", files)
  assert [report["added"] for report in reports] == [11, 15, 10, 8, 5]
  assert reports[2]["file"] == alipay
  retry = await action("accounting_bill_import", book=book, file=alipay)
  assert retry["duplicates"] == 10 and retry["added"] == 0

  rejected = await action("accounting_bill_import", book=book, file=broken.id, error=True)
  assert "支出金额不符" in rejected["message"]

  def preview_args(book, chart):
    return {
      "book": book,
      "status": "all",
      "detail": True,
      "limit": 60,
      "default_expense": chart["5099"],
      "default_income": chart["4003"],
      "fee_account": chart["5009"],
      "rules": [{"title_contains": "双人餐", "account": chart["5001"]}],
    }

  args = preview_args(book, chart)
  page = await query("accounting_bill_preview", **args)
  second, second_chart, _ = await prepare_book("倒序虚构账簿", files[::-1])
  second_page = await query("accounting_bill_preview", **preview_args(second, second_chart))

  def comparable(page, chart):
    names = {identity: code for code, identity in chart.items()}
    return [
      (
        row["date"],
        row["status"],
        row["inferred"],
        [(item["source"], item["name"]) for item in row["items"]],
        [
          (names[line["account_id"]], line["side"], line["value"])
          for line in (row["proposal"] or {}).get("lines", [])
        ],
      )
      for row in page["rows"]
    ]

  assert comparable(page, chart) == comparable(second_page, second_chart)
  (fees,) = [
    row["proposal"]
    for row in page["rows"]
    if row["proposal"]
    and any(line["account_id"] == chart["5009"] for line in row["proposal"]["lines"])
  ]
  assert {line["account_id"]: line["value"] for line in fees["lines"]} == {
    chart["1002"]: "19.90",
    chart["1004"]: "20.00",
    chart["5009"]: "0.10",
  }
  assert any(row["status"] == "pending" and "美团" in row["reason"] for row in page["rows"])
  generated = await _review_generate(mcp, args, page)
  draft_ids = [row["id"] for row in generated["drafts"]]
  assert len(draft_ids) == sum(row["status"] == "ready" for row in page["rows"])
  assert not generated["linked"]
  for tx in draft_ids:
    posted = await action("accounting_post", book=book, tx=tx)
    assert posted["state"] == "posted"

  balances = await query("accounting_balances", book=book)
  by_code = {row["code"]: Decimal(row["closing"]) for row in balances["rows"]}
  for code, name in [("1002", BANK_A), ("1003", BANK_B)]:
    rows = _rows(name)
    assert by_code[code] == sum(
      (row.value if row.direction == "收入" else -row.value for row in rows), Decimal(0)
    )

  for identity in files:
    repeated = await action("accounting_bill_import", book=book, file=identity)
    assert repeated["added"] == 0 and repeated["count"] == repeated["duplicates"]
  adjacent = await action("accounting_bill_import", book=book, file=overlap.id)
  assert adjacent["added"] == 0 and adjacent["duplicates"] == 1
  repeated = await query("accounting_bill_preview", **args)
  assert repeated["total"] == page["total"]
  assert all(row["status"] != "ready" for row in repeated["rows"])
  assert await query("accounting_balances", book=book) == balances

  draft = next(
    draft
    for draft in generated["drafts"]
    if set(draft["evidence"]) == set(fees["evidence"])
  )
  voucher = await mcp.read(draft["id"])
  row = next(item for item in page["rows"] if item["proposal"] == fees)
  wechat_id = next(item["id"] for item in row["items"] if item["source"] == "wechat")
  assert wechat_id in voucher["evidence"]
  bill_row = await mcp.read(wechat_id)
  assert any(
    link["relation"] == "bill_file" and link["id"] == members[0]["id"]
    for link in bill_row["links"]
  )
  expansion = await mcp.tool(
    "expand_entities", entities=[f"block:{members[0]['id']}"], direction="out"
  )
  (member,) = expansion["results"]
  assert any(
    rel["content"] == "core.zip.member" and rel["to_block_id"] == archive.id
    for rel in member["graph"]["relations"]
  )


@pytest.mark.database
async def test_large_attachment_read_keeps_file_metadata(mail_mcp):
  mcp = mail_mcp
  body = "虚构账单内容\n" * 4000
  async with graph_uow() as graph:
    file = await store_file(graph, body.encode(), "明细.txt", "text/plain")
    assert file.id is not None
    await graph.blocks.edit_block(file.id, resolver="core.text.v1")
    attachment = await graph.blocks.create(
      BlockForm(
        resolver="extensions.mail.mime_part.v1",
        content=CanonicalMimePart(
          filename="明细.txt", media_type="text/plain"
        ).model_dump_json(),
      )
    )
    assert attachment.id is not None
    await graph.relations.create(attachment.id, file.id, "content")

  read = await mcp.client.call_tool("read_blocks", {"blocks": [attachment.id]})
  assert not read.is_error and read.structured_content is not None
  assert [item.type for item in read.content] == ["text"]
  (row,) = read.structured_content["results"]
  content = row["content"]
  assert content["root"]["filename"] == "明细.txt"
  child = content["content"]
  assert child["block"]["id"] == file.id
  assert child["block"]["file_metadata"]["filename"] == "明细.txt"
  assert child["block"]["file_metadata"]["media_type"] == "text/plain"
  assert body not in read.content[0].model_dump()["text"]
  assert "solved_content" not in child
  opened = await mcp.client.call_tool("read_blocks", {"blocks": [child["block"]["id"]]})
  resource = await mcp.client.read_resource(
    opened.structured_content["results"][0]["content"]["resource"]
  )
  assert resource.contents[0].model_dump()["text"] == body


@pytest.mark.database
async def test_late_bank_file_adds_evidence_to_posted_voucher(mcp):
  query, action = mcp.query, mcp.action
  async with graph_uow() as graph:
    platform = await store_file(graph, WECHAT.read_bytes(), "虚构平台明细")
    bank = await store_file(graph, BANK_B.read_bytes(), "虚构银行明细")
  book, chart = await _personal_book(mcp, "补导对账验收")
  await action("accounting_bill_import", book=book, file=platform.id)
  methods = {"建设银行储蓄卡(2222)": chart["1003"], "零钱": chart["1004"]}
  await action("accounting_bill_map", book=book, methods=methods)
  day = {"book": book, "detail": True, "start": "2031-06-09", "end": "2031-06-09"}
  result = await query("accounting_bill_preview", **day)
  (item,) = [
    item for row in result["rows"] for item in row["items"] if item["name"] == "示例双人餐"
  ]
  args = {**day, "rows": [item["id"]], "overrides": {item["id"]: chart["5001"]}}
  before = await query("accounting_bill_preview", **args)
  assert before["rows"][0]["status"] == "ready"
  tx = await _issue_one(mcp, args, before, post=True)
  balances = await query("accounting_balances", book=book)

  await action("accounting_bill_import", book=book, file=bank.id)
  after = await query("accounting_bill_preview", **args)
  assert after["rows"][0]["status"] == "link" and after["rows"][0]["voucher"] == tx
  stale = await action(
    "accounting_bill_generate", **args, token=before["token"], error=True
  )
  assert "预览内容已变" in stale["message"]
  linked = await _review_generate(mcp, args, after)
  assert linked == {"drafts": [], "linked": [tx]}
  assert await query("accounting_balances", book=book) == balances
  voucher = await query("accounting_voucher", book=book, tx=tx)
  assert len(voucher["evidence"]) == 2


@pytest.mark.database
@pytest.mark.skipif(
  os.getenv("INKCRE_MEASURE_BILLS") != "1",
  reason="run pdm run test:bill-scale for 3500 rows",
)
async def test_bill_scale_measurement(mcp):
  """One functional run at the stated size. Count statements at the DB boundary."""
  from time import perf_counter
  from json import dumps

  from openpyxl import Workbook  # pyrefly: ignore[untyped-import]
  from extensions.accounting.bill_formats import WECHAT as HEADER

  def statement(size, prefix):
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet()
    for text in (
      "起始时间：[2031-06-01 00:00:00]",
      "终止时间：[2031-06-30 23:59:59]",
      f"共{size}笔记录",
      "收入：0笔 0.00元",
      f"支出：{size}笔 {size}.00元",
      "中性交易：0笔 0.00元",
    ):
      sheet.append([text])
    sheet.append(HEADER.split("|"))
    for number in range(size):
      at = f"2031-06-{1 + number % 28:02} 09:00:00"
      sheet.append(
        [
          at,
          "商户消费",
          "虚构商户",
          "虚构商品",
          "支出",
          "1.00",
          "零钱",
          "支付成功",
          f"{prefix}{number}",
          "/",
          "/",
        ]
      )
    raw = BytesIO()
    workbook.save(raw)
    return raw.getvalue()

  async with graph_uow() as graph:
    files = [
      await store_file(graph, statement(size, prefix), prefix)
      for size, prefix in [(2000, "假账单A"), (1500, "假账单B")]
    ]
  book, chart = await _personal_book(mcp, "3500行测量")
  await mcp.action("accounting_bill_map", book=book, methods={"零钱": chart["1004"]})

  async def measure(name, invoke, operation, **params):
    with record_sql(transactions=False) as statements:
      start = perf_counter()
      result = await invoke(operation, **params)
    calls = len(statements)
    elapsed = perf_counter() - start
    print(
      f"BILL_MEASURE {name} SQL={calls} local={elapsed:.3f}s "
      f"projected={elapsed + calls * 0.2:.3f}s"
    )
    assert elapsed + calls * 0.2 < 15
    return result

  for file, size in zip(files, [2000, 1500], strict=True):
    receipt = await measure(
      f"import-{size}", mcp.action, "accounting_bill_import", book=book, file=file.id
    )
    assert receipt["added"] == size
  args = {"book": book, "status": "ready", "default_expense": chart["5001"]}
  page = await measure("preview-3500", mcp.query, "accounting_bill_preview", **args)
  assert page["total"] == 3500

  payload = len(dumps(page, ensure_ascii=False).encode())
  token, generated, batches = page["token"], 0, 0
  while token:
    batch = await measure(
      f"generate-post-{batches + 1}",
      mcp.action,
      "accounting_bill_generate",
      **args,
      token=token,
      post=True,
    )
    batches += 1
    assert batch["generated"] == batch["posted"] == min(300, 3500 - generated)
    generated += batch["generated"]
    payload += len(dumps(batch, ensure_ascii=False).encode())
    token = batch["next_token"]
  assert (generated, batches) == (3500, 12)
  print(f"BILL_MEASURE review and generation payload={payload} bytes")
  assert payload < 300_000
  async with graph_uow() as uow:
    vouchers = await Graph(uow).children(book, "transaction")
    assert sorted(content(row)["number"] for row in vouchers) == list(range(1, 3501))


def test_sparse_xls_is_rejected_before_cells_are_materialized():
  from struct import pack

  raw = BANK_A.read_bytes()
  cell = pack("<HHHH", 0xFD, 10, 4, 8)
  assert raw.count(cell) == 1
  for row, column in [(65500, 8), (4, 250)]:
    malformed = raw.replace(cell, pack("<HHHH", 0xFD, 10, row, column))
    with pytest.raises(BillError, match="工作表行列范围"):
      parse_statement(malformed)


def test_merchant_orders_can_only_claim_an_available_payment_once():
  payment = replace(sample(WECHAT, "商户消费", "15.00"), party="美团")
  debit = replace(sample(BANK_A, "消费", "15.00"), note="***")
  order = replace(sample(MEITUAN, "支付", "15.00"), at=payment.at, method="微信支付")
  direct = replace(order, number="另一单", method=payment.method)
  rows = [Item(1, payment), Item(2, debit), Item(3, order)]

  def payments(groups: list[Group]):
    return {tuple(item.id for item in group.items) for group in groups}

  assert payments(reconcile(rows, {}, [])) == {(1, 2, 3)}
  assert payments(reconcile(rows, {}, [], omitted={1})) == {(1,), (2,), (3,)}
  apart = {2: {3}, 3: {2}}
  assert payments(reconcile(rows, {}, [], distinct=apart)) == {(1, 2), (3,)}
  # The bank and WeChat records together can support only one order.
  rows.append(Item(4, direct))
  assert payments(reconcile(rows, {}, [])) == {(1, 2), (3,), (4,)}
  explicit = [Group([rows[2]], [rows[1]])]
  assert payments(reconcile(rows, {}, [], matches=explicit)) == {(1,), (3, 2), (4,)}


def test_masked_bank_matching_and_unknown_wallet_funding():
  platform = sample(WECHAT, "商户消费", "15.00")
  bank = sample(BANK_A, "消费", "15.00")
  masked = replace(bank, note="***")
  grouped = reconcile([Item(1, platform), Item(2, masked)], {}, [])
  assert len(grouped) == 1 and "银行附言缺少渠道佐证" in grouped[0].inferred
  self_transfer = replace(masked, kind="转账支取", bank_peer="6200000000000002222")
  transfer_coverage = [(self_transfer.bank_peer, "2031-06-01", "2031-06-30")]
  groups = reconcile([Item(1, platform), Item(2, self_transfer)], {}, transfer_coverage)
  assert all(len(group.items) == 1 for group in groups)
  assert next(group for group in groups if group.primary[0].id == 2).counterpart

  for other in [replace(masked, note="支付宝-示例"), replace(masked, bank_account="2222")]:
    assert all(
      len(group.items) == 1
      for group in reconcile([Item(1, platform), Item(2, other)], {}, [])
    )
  no_tail = replace(platform, method="建设银行储蓄卡")
  unbound = reconcile([Item(1, no_tail), Item(2, masked)], {}, [])
  assert all(len(group.items) == 1 and group.pending for group in unbound)
  other_account = replace(
    masked, number="虚构跨账户扣款", method="建行账户(9999)", bank_account="9999"
  )
  account_map = {no_tail.method: 1, masked.method: 1, other_account.method: 1}
  ambiguous_account = reconcile(
    [Item(1, no_tail), Item(2, masked), Item(3, other_account)],
    account_map,
    [],
  )
  assert all(len(group.items) == 1 and group.pending for group in ambiguous_account)

  wallet = sample(ALIPAY, "账户存取", "50.00")
  recharge = sample(BANK_A, "充值", "50.00")
  for rows in [[Item(1, wallet), Item(2, recharge)], [Item(2, recharge), Item(1, wallet)]]:
    assert len(reconcile(rows, {}, [])) == 1
  full_peer = replace(self_transfer, bank_peer="6299999999999992222")
  peers = reconcile([Item(1, full_peer)], {"建设银行储蓄卡(2222)": 2}, transfer_coverage)
  assert peers[0].pending and not peers[0].counterpart
  other_recharge = replace(recharge, method="建行账户(9999)", bank_account="9999")
  second_wallet = replace(wallet, number="同额第二笔充值")
  assert all(
    group.pending
    for group in reconcile(
      [Item(1, wallet), Item(2, recharge), Item(3, other_recharge), Item(4, second_wallet)],
      {},
      [],
    )
  )
  ordinary = replace(recharge, kind="消费")
  assert any(
    group.primary[0].id == 1 and group.pending and not group.bank
    for group in reconcile([Item(2, ordinary), Item(1, wallet)], {}, [])
  )
  explicit_balance = replace(wallet, method="支付宝余额")
  assert all(
    len(group.items) == 1
    for group in reconcile([Item(2, recharge), Item(1, explicit_balance)], {}, [])
  )


async def _seed_bill_rows(book: int, rows: list[BillRow]) -> list[int]:
  async with graph_uow() as uow:
    blocks = await Graph(uow).add_many(
      "bill_row", [{**asdict(row), "key": row.key} for row in rows], book
    )
    return list(map(row_id, blocks))


def _meituan_order(payment: BillRow, delay: int) -> BillRow:
  return replace(
    sample(MEITUAN, "退款", "15.00"),
    at=(datetime.fromisoformat(payment.at) + timedelta(seconds=delay)).isoformat(),
    amount=payment.amount,
    direction=payment.direction,
    name="虚构美团订单",
  )


async def _review_book(mcp, methods):
  from uuid import uuid4

  book, chart = await _personal_book(mcp, f"审查复验 {uuid4()}")
  mapping = {method: chart[code] for method, code in methods.items()}
  await mcp.action("accounting_bill_map", book=book, methods=mapping)
  return {
    "book": book,
    "status": "all",
    "detail": True,
    "default_expense": chart["5001"],
    "default_income": chart["4003"],
  }


async def _review_preview(mcp, args):
  return await mcp.query("accounting_bill_preview", **args)


async def _review_generate(mcp, args, page=None):
  if page is None:
    page = await _review_preview(mcp, args)
  return await mcp.action("accounting_bill_generate", **args, token=page["token"])


async def _issue_one(mcp: ProgramClient, args, page=None, *, post: bool) -> int:
  (draft,) = (await _review_generate(mcp, args, page))["drafts"]
  tx = draft["id"]
  if post:
    await mcp.action("accounting_post", book=args["book"], tx=tx)
  return tx


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
@pytest.mark.parametrize("bank_first", [False, True])
async def test_review_ambiguous_bank_keeps_existing_ownership(mcp, posted, bank_first):
  platform = sample(WECHAT, "商户消费", "15.00")
  bank = replace(sample(BANK_A, "消费", "15.00"), note="***")
  second = replace(platform, number="虚构同额交易二")

  args = await _review_book(mcp, {platform.method: "1002", bank.method: "1002"})
  book = args["book"]
  bank_id = 0
  if bank_first:
    (bank_id,) = await _seed_bill_rows(book, [bank])
    assert (await _review_preview(mcp, args))["rows"][0]["status"] == "ready"
  initial = await _seed_bill_rows(book, [platform, second])
  if bank_first:
    # No way to confirm which platform item should own the single bank row.
    blocked = await _review_preview(mcp, args)
    assert len(blocked["rows"]) == 3 and all(
      row["status"] == "pending" for row in blocked["rows"]
    )
    fixed = {**args, "rows": [initial[0]], "matches": {bank_id: initial[0]}}
  else:
    fixed = {**args, "rows": [initial[0]]}
  tx = await _issue_one(mcp, fixed, post=posted)
  if not bank_first:
    (bank_id,) = await _seed_bill_rows(book, [bank])
    page = await _review_preview(mcp, args)
    bank_group = next(row for row in page["rows"] if row["items"][0]["id"] == bank_id)
    assert bank_group["status"] == "pending" and "matches" in bank_group["reason"]
    assert not (await _review_generate(mcp, args, page))["drafts"]
    fixed = {**args, "rows": [bank_id], "matches": {bank_id: initial[0]}}
    page = await _review_preview(mcp, fixed)
    assert page["rows"][0]["status"] == "link"
    assert await _review_generate(mcp, fixed, page) == {"drafts": [], "linked": [tx]}

  final = await _review_preview(mcp, args)
  (owned,) = [row for row in final["rows"] if row["voucher"] == tx]
  assert owned["status"] == ("posted" if posted else "draft")
  assert {item["id"] for item in owned["items"]} == {initial[0], bank_id}

  # A later, extra bank candidate cannot claim the existing platform evidence.
  (extra,) = await _seed_bill_rows(book, [replace(bank, number="虚构另一银行流水")])
  separate = {**args, "rows": [extra], "independent": [extra]}
  page = await _review_preview(mcp, separate)
  (suspect,) = page["rows"]
  assert suspect["status"] == "pending"
  assert {entry["row"]: entry["vouchers"] for entry in suspect["duplicates"]} == {
    bank_id: [tx],
    initial[0]: [tx],
    initial[1]: [],
  }
  separate = {**separate, "separate_from": {extra: [bank_id, *initial]}}
  page = await _review_preview(mcp, separate)
  assert page["rows"][0]["status"] == "ready"
  assert len((await _review_generate(mcp, separate, page))["drafts"]) == 1
  assert all(
    row["status"] != "ready"
    for row in (await _review_preview(mcp, {**args, "rows": [extra]}))["rows"]
  )


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
@pytest.mark.parametrize("incoming_first", [False, True])
async def test_review_transfer_single_side_and_legacy_classification(
  mcp,
  posted,
  incoming_first,
):
  outgoing = sample(BANK_A, "转账支取", "100.00")
  incoming = sample(BANK_B, "转账存入", "100.00")
  pair = [incoming, outgoing] if incoming_first else [outgoing, incoming]

  account_codes = {outgoing.method: "1002", incoming.method: "1003"}
  args = await _review_book(mcp, account_codes)
  book = args["book"]
  (row_id,) = await _seed_bill_rows(book, pair[:1])
  page = await _review_preview(mcp, args)
  assert page["rows"][0]["status"] == "ready"
  proposal = page["rows"][0]["proposal"]
  assert len({line["account_id"] for line in proposal["lines"]}) == 2
  assert args["default_expense"] not in {line["account_id"] for line in proposal["lines"]}
  tx = await _issue_one(mcp, args, page, post=posted)
  (other_id,) = await _seed_bill_rows(book, pair[1:])
  page = await _review_preview(mcp, args)
  assert page["rows"][0]["status"] == "link" and page["rows"][0]["attach"] == [other_id]
  assert (await _review_generate(mcp, args, page))["linked"] == [tx]

  # Reproduce a draft/posted voucher made before the counterpart was known.
  legacy = await _review_book(mcp, {pair[0].method: account_codes[pair[0].method]})
  legacy_book = legacy["book"]
  (legacy_row,) = await _seed_bill_rows(legacy_book, pair[:1])
  initial = await _review_preview(mcp, legacy)
  assert initial["rows"][0]["status"] == "pending"
  category = legacy["default_income" if incoming_first else "default_expense"]
  explicit = {**legacy, "overrides": {legacy_row: category}}
  first = await _review_preview(mcp, explicit)
  old_tx = await _issue_one(mcp, explicit, first, post=posted)
  (late_id,) = await _seed_bill_rows(legacy_book, pair[1:])
  chart = await _chart(mcp, legacy_book)
  other_account = chart[account_codes[pair[1].method]]
  mapping = {pair[1].method: other_account}
  await mcp.action("accounting_bill_map", book=legacy_book, methods=mapping)
  report = await _review_preview(mcp, {**legacy, "rows": [late_id]})
  (problem,) = report["rows"]
  assert problem["status"] == "pending" and problem["voucher"] == old_tx
  assert ("冲销" if posted else "删除草稿") in problem["reason"]
  if not posted:
    revision = dict(first["rows"][0]["proposal"])
    revision["lines"] = [{**line, "value": "99.00"} for line in revision["lines"]]
    edited = {"book": legacy_book, "tx": old_tx, "voucher": revision}
    await mcp.action("accounting_edit_draft", **edited)
    result = await mcp.action("accounting_post", book=legacy_book, tx=old_tx)
    assert result["state"] == "posted"
    report = await _review_preview(mcp, {**legacy, "rows": [late_id]})
    assert report["rows"][0]["differences"][str(old_tx)]["actual_funds"]


@pytest.mark.database
async def test_bill_order_preserves_funds_and_classification(mcp):
  mapped = replace(sample(WECHAT, "商户消费", "66.60"), party="美团")
  masked = sample(BANK_B, "消费", "66.60")
  detail = _meituan_order(mapped, 10)
  source_transfer = sample(BANK_A, "转账支取", "100.00")
  target_transfer = sample(BANK_B, "转账存入", "100.00")
  combined_bank = sample(BANK_A, "消费", "12.50")
  orders = [
    row for row in _rows(ALIPAY) if row.day == combined_bank.day and row.direction == "支出"
  ]
  assert len(orders) == 2 and sum(row.value for row in orders) == combined_bank.value
  recharge = sample(BANK_A, "充值", "50.00")
  wallet = sample(ALIPAY, "账户存取", "50.00")
  pocket = replace(
    wallet,
    number="虚构小荷包",
    at="2031-06-18T09:00:00+08:00",
    name="转入支付宝小荷包",
    direction="支出",
    transfer="支付宝小荷包",
    method=orders[0].method,
    amount="4.00",
  )
  pocket_bank = replace(
    recharge,
    number="虚构小荷包银行流水",
    at="2031-06-18T00:00:00+08:00",
    amount="4.00",
  )
  redemption = replace(
    mapped,
    number="虚构零钱通转出",
    kind="零钱通转出-到CCB(1111)",
    method=orders[0].method,
    direction="/",
    transfer="零钱通",
    amount="27.00",
    at="2031-06-21T09:00:00+08:00",
  )
  payout = replace(
    source_transfer,
    number="虚构到账",
    at="2031-06-25T00:00:00+08:00",
    kind="基金赎回",
    note="基金赎回",
    direction="收入",
    amount="27.00",
    bank_peer="",
  )
  platforms = [mapped, *orders, wallet, pocket, redemption, detail]
  banks_a = [source_transfer, combined_bank, recharge, pocket_bank, payout]
  banks_b = [target_transfer, masked]
  methods = {
    mapped.method: "1003",
    orders[0].method: "1002",
    source_transfer.method: "1002",
    target_transfer.method: "1003",
    "零钱通": "1005",
    "支付宝余额": "1006",
    "支付宝小荷包": "1007",
  }

  async def apply(args):
    await _review_generate(mcp, args)
    batch = {"book": args["book"], "start": "2031-06-01", "end": "2031-06-30"}
    await mcp.action("accounting_bill_post", **batch)

  async def finish(args):
    await apply(args)
    remaining = await _review_preview(mcp, args)
    assert all(row["status"] == "posted" for row in remaining["rows"]), remaining
    balances = await mcp.query("accounting_balances", book=args["book"])
    return {row["code"]: row["closing"] for row in balances["rows"]}

  async def settle(initial, later=(), *, drafts=False):
    args = await _review_book(mcp, methods)
    book = args["book"]
    for rows in initial:
      await _seed_bill_rows(book, rows)
    if later:
      await (_review_generate(mcp, args) if drafts else apply(args))
    for rows in later:
      ids = await _seed_bill_rows(book, rows)
      if rows is banks_a and platforms in initial:
        preview = await _review_preview(mcp, args)
        (shared,) = [row for row in preview["rows"] if row["shared_attach"]]
        assert list(shared["shared_attach"].values()) == [[ids[1]], [ids[1]]]
    return await finish(args)

  all_rows = platforms + banks_a + banks_b
  closing = await settle([all_rows])
  assert await settle([all_rows[::-1]]) == closing
  assert await settle([banks_a], [banks_b, platforms]) == closing
  assert await settle([banks_b], [banks_a, platforms]) == closing
  assert await settle([platforms], [banks_b, banks_a]) == closing
  assert await settle([platforms, banks_a], [banks_b]) == closing
  assert await settle([platforms, banks_b], [banks_a]) == closing
  assert await settle([platforms], [banks_b, banks_a], drafts=True) == closing
  assert await settle([banks_b, banks_a], [platforms]) == closing

  # A merchant receipt arrived and was posted before the funding evidence.
  args = await _review_book(mcp, methods)
  book = args["book"]
  (merchant_id,) = await _seed_bill_rows(book, [detail])
  account = (await _chart(mcp, book))["1003"]
  await apply(
    {
      **args,
      "independent": [merchant_id],
      "funding_accounts": {merchant_id: account},
    },
  )
  late = await _seed_bill_rows(book, banks_a + banks_b)
  pending = await _review_preview(mcp, {**args, "rows": [late[-1]]})
  (candidate,) = pending["rows"]
  assert candidate["status"] == "pending"
  assert candidate["duplicates"][0]["row"] == merchant_id
  (tx,) = candidate["duplicates"][0]["vouchers"]
  before = await mcp.query("accounting_voucher", book=book, tx=tx)
  await _seed_bill_rows(book, platforms[:-1])
  assert await finish(args) == closing
  after = await mcp.query("accounting_voucher", book=book, tx=tx)
  assert set(after.pop("evidence")) > set(before.pop("evidence"))
  assert after == before
  for code, rows in [("1002", banks_a), ("1003", banks_b)]:
    assert Decimal(closing[code]) == sum(flow(row) for row in rows)
  assert Decimal(closing["1005"]) == Decimal("-27")
  assert Decimal(closing["1007"]) == Decimal("4")
  assert Decimal(closing["4003"]) == Decimal("0")


@pytest.mark.database
async def test_compact_bill_summary_and_bulk_decisions(mcp):
  merchant = sample(MEITUAN, "支付", "15.00")
  second = replace(merchant, number="虚构忽略项", name="虚构忽略项")
  alipay = sample(ALIPAY, "日用百货", "30.00")
  empty = replace(alipay, number="虚构未指明付款", method="")

  args = await _review_book(mcp, {})
  book = args["book"]
  _, ignored_id, empty_id = await _seed_bill_rows(book, [merchant, second, empty])
  chart = await _chart(mcp, book)
  summary = await mcp.query("accounting_bill_preview", book=book)
  assert summary["summary"]["statuses"]["groups"][0]["count"] == 3
  assert "rows" not in summary and len(summary["token"]) == 64
  chosen = {
    **args,
    "funding_accounts": {empty_id: chart["1006"]},
    "resolutions": [
      {"source": "meituan", "title_contains": "虚构忽略项", "decision": "ignore"},
      {
        "source": "meituan",
        "decision": "independent",
        "funding_account": chart["1004"],
      },
    ],
  }
  invalid = {**chosen, "matches": {book: empty_id}}
  error = await mcp.query("accounting_bill_preview", **invalid, error=True)
  assert "指定账单行不属于本账簿" in error["message"]
  page = await _review_preview(mcp, chosen)
  assert {row["status"] for row in page["rows"]} == {"ignored", "ready"}
  result = await _review_generate(mcp, chosen, page)
  assert len(result["drafts"]) == 2
  assert any(
    row["status"] == "ignored" and row["items"][0]["id"] == ignored_id
    for row in (await _review_preview(mcp, args))["rows"]
  )
  batch = {"book": book, "vouchers": [item["id"] for item in result["drafts"]]}
  assert (await mcp.action("accounting_bill_post", **batch))["posted"] == 2
  restore = {**args, "rows": [ignored_id], "restore": [ignored_id]}
  await _review_generate(mcp, restore)
  restored = await _review_preview(mcp, {**args, "rows": [ignored_id]})
  assert restored["rows"][0]["status"] == "pending"


def test_alipay_pocket_direction_is_taken_from_the_transfer():
  from extensions.accounting.bill_formats import _alipay

  row = [
    "2031-06-03 10:00:00",
    "账户存取",
    "虚构账户",
    "/",
    "转入支付宝小荷包",
    "支出",
    "4.00",
    "建设银行储蓄卡(1111)",
    "交易成功",
    "虚构小荷包交易",
    "/",
    "/",
    "",
  ]
  parsed = _alipay(row)
  assert parsed.transfer == "支付宝小荷包" and flow(parsed) == Decimal("-4.00")
  row[4], row[5] = "转出支付宝小荷包", "收入"
  assert flow(_alipay(row)) == Decimal("4.00")


@pytest.mark.database
async def test_latest_bill_status_keeps_export_provenance(mcp):
  text = ALIPAY.read_bytes().decode("gb18030")
  original = parse_statement(ALIPAY.read_bytes())
  target = next(
    row for row in original.rows if row.status == "交易成功" and row.direction == "支出"
  )
  lines = text.splitlines()
  newer = "\n".join(
    line.replace(target.status, "支付成功")
    if target.number in line
    else line.replace("2031-07-01 10:00:00", "2031-07-02 10:00:00")
    if line.startswith("导出时间")
    else line
    for line in lines
  ).encode("gb18030")
  assert parse_statement(newer).exported_at > original.exported_at

  async with graph_uow() as graph:
    old = await store_file(graph, ALIPAY.read_bytes(), "旧支付宝样本")
    new = await store_file(graph, newer, "新支付宝样本")
  for files in [(old, new), (new, old)]:
    args = await _review_book(mcp, {})
    book = args["book"]
    for file in files:
      await mcp.action("accounting_bill_import", book=book, file=file.id)
    page = await _review_preview(mcp, args)
    assert any(
      item["name"] == target.name
      and item["status"] == "支付成功"
      and item["status_file"] == new.id
      for group in page["rows"]
      for item in group["items"]
    )


@pytest.mark.database
async def test_shared_debit_releases_only_reversed_order(mcp):
  bank = sample(BANK_A, "消费", "12.50")
  orders = [row for row in _rows(ALIPAY) if row.day == bank.day and row.direction == "支出"]

  args = await _review_book(mcp, {orders[0].method: "1002", bank.method: "1002"})
  book = args["book"]
  identities = await _seed_bill_rows(book, orders)
  result = await _review_generate(mcp, args)
  for item in result["drafts"]:
    await mcp.action("accounting_post", book=book, tx=item["id"])
  (bank_id,) = await _seed_bill_rows(book, [bank])
  await _review_generate(mcp, args)
  different_category = (await _chart(mcp, book))["5002"]
  (complete,) = (
    await _review_preview(mcp, {**args, "default_expense": different_category})
  )["rows"]
  assert complete["status"] == "posted" and not complete["differences"]
  assert set(complete["vouchers"]) == {item["id"] for item in result["drafts"]}
  old, survivor = result["drafts"]
  await mcp.action(
    "accounting_reverse",
    book=book,
    tx=old["id"],
    body={"date": bank.day, "reason": "重建一笔订单"},
  )
  (row,) = (page := await _review_preview(mcp, args))["rows"]
  assert row["status"] == "ready"
  assert row["vouchers"] == [survivor["id"]]
  (new,) = (await _review_generate(mcp, args, page))["drafts"]
  assert set(new["evidence"]) == {old["evidence"][0], bank_id}
  await mcp.action("accounting_post", book=book, tx=new["id"])
  assert (await _review_preview(mcp, args))["rows"][0]["status"] == "posted"
  assert len(identities) == 2


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
async def test_mixed_payment_does_not_reuse_a_booked_bank_line(mcp, posted):
  order = replace(sample(ALIPAY, "家居家装", "25.00"), amount="8.00", mixed=True)
  bank = replace(sample(BANK_A, "消费", "12.34"), at=order.at, amount="3.00")
  args = await _review_book(
    mcp, {order.method: "1002", bank.method: "1002", "支付宝余额": "1006"}
  )
  book = args["book"]
  (bank_id,) = await _seed_bill_rows(book, [bank])
  initial = await _review_preview(mcp, args)
  await _issue_one(mcp, args, initial, post=posted)
  (order_id,) = await _seed_bill_rows(book, [order])
  choice = {**args, "matches": {bank_id: order_id}}
  (later,) = (await _review_preview(mcp, choice))["rows"]
  assert later["status"] == "pending" and later["differences"]
  voucher = initial["rows"][0]["proposal"]
  voucher = {
    "date": voucher["date"],
    "lines": voucher["lines"],
    "evidence": [bank_id, order_id],
    "memo": "不应重复拆分",
  }
  result = await mcp.action(
    "accounting_create_draft", book=book, voucher=voucher, error=True
  )
  assert "账单行已由有效凭证引用" in result["message"]


@pytest.mark.database
async def test_summary_token_covers_unseen_rows_and_continues(mcp):
  order = sample(WECHAT, "商户消费", "15.00")
  debit = sample(BANK_A, "消费", "15.00")
  all_rows = await _review_book(mcp, {order.method: "1002", debit.method: "1002"})
  book = all_rows["book"]
  ids = await _seed_bill_rows(
    book, [replace(row, number=str(i)) for row in (order, debit) for i in range(4)]
  )
  args = {
    **all_rows,
    "detail": False,
    "status": "ready",
    "matches": dict(zip(ids[4:], ids[:4], strict=True)),
  }
  empty = {**args, "status": "posted"}
  assert (await _review_generate(mcp, empty))["generated"] == 0
  assert not any(
    "用户指定流水" in row["inferred"]
    for row in (await _review_preview(mcp, all_rows))["rows"]
  )
  review = await _review_preview(mcp, args)
  await _seed_bill_rows(book, [replace(order, number="未复核的行", mixed=True)])
  stale = {**args, "token": review["token"], "batch_size": 1}
  error = await mcp.action("accounting_bill_generate", **stale, error=True)
  assert "预览内容已变" in error["message"]
  fresh = await _review_preview(mcp, args)
  token = fresh["token"]
  for saved in (2, 4):
    batch = {**args, "token": token, "batch_size": 2, "post": True}
    applied = await mcp.action("accounting_bill_generate", **batch)
    assert applied["generated"] == applied["posted"] == 2
    page = await _review_preview(mcp, all_rows)
    assert sum("用户指定流水" in row["inferred"] for row in page["rows"]) == saved
    token = applied["next_token"]
    assert bool(token) == (saved < 4)


@pytest.mark.database
@pytest.mark.parametrize(
  ("first", "party", "delay"),
  [
    ("funds", "虚构对方", 0),
    ("merchant_draft", "虚构对方", 0),
    ("merchant_posted", "美团", 11),
  ],
)
async def test_merchant_review_finds_same_amount_on_other_accounts(
  mcp, first, party, delay
):
  platform = replace(
    sample(WECHAT, "商户消费", "15.00"), name="虚构平台流水", party=party, kind="商户消费"
  )
  bank = sample(BANK_A, "消费", "15.00")
  merchant = _meituan_order(platform, delay)

  args = await _review_book(mcp, {platform.method: "1002", bank.method: "1002"})
  book = args["book"]
  chart = await _chart(mcp, book)
  (merchant_id,) = await _seed_bill_rows(book, [merchant])
  standalone = {
    **args,
    "rows": [merchant_id],
    "independent": [merchant_id],
    "funding_accounts": {merchant_id: chart["1004"]},
  }
  merchant_tx = None
  if first != "funds":
    merchant_tx = await _issue_one(mcp, standalone, post=first == "merchant_posted")

  (bank_id,) = await _seed_bill_rows(book, [bank])
  funds = {**args, "rows": [bank_id]}
  page = await _review_preview(mcp, funds)
  if merchant_tx is not None:
    (suspect,) = page["rows"]
    assert suspect["status"] == "pending"
    assert suspect["duplicates"] == [{"row": merchant_id, "vouchers": [merchant_tx]}]
    assert not (await _review_generate(mcp, funds, page))["drafts"]
    if first == "merchant_draft":
      rejected = await mcp.action("accounting_post", book=book, tx=merchant_tx, error=True)
      assert "归属冲突" in rejected["message"]
    await _seed_bill_rows(book, [platform])
    (suspect,) = (await _review_preview(mcp, funds))["rows"]
    assert len(suspect["items"]) == 2
    assert suspect["status"] == "pending"
    assert suspect["duplicates"] == [{"row": merchant_id, "vouchers": [merchant_tx]}]
    return

  (suspect,) = (await _review_preview(mcp, standalone))["rows"]
  assert suspect["status"] == "pending"
  assert suspect["duplicates"] == [{"row": bank_id, "vouchers": []}]
  tx = await _issue_one(mcp, funds, page, post=True)
  (platform_id,) = await _seed_bill_rows(book, [platform])
  (suspect,) = (await _review_preview(mcp, standalone))["rows"]
  assert {peer["row"]: peer["vouchers"] for peer in suspect["duplicates"]} == {
    bank_id: [tx],
    platform_id: [],
  }
  reviewed = [bank_id]
  standalone = {**standalone, "separate_from": {merchant_id: reviewed}}
  (partial,) = (await _review_preview(mcp, standalone))["rows"]
  assert partial["status"] == "pending"
  assert partial["duplicates"] == [{"row": platform_id, "vouchers": []}]
  reviewed.append(platform_id)
  confirmed = await _review_preview(mcp, standalone)
  assert confirmed["rows"][0]["status"] == "ready"
  assert len((await _review_generate(mcp, standalone, confirmed))["drafts"]) == 1


@pytest.mark.database
@pytest.mark.parametrize("bank_arrival", ["together", "after_draft", "after_post"])
async def test_meituan_credit_purchase_and_repayment_are_distinct(mcp, bank_arrival):
  bank = replace(
    sample(BANK_B, "消费", "23.40"),
    amount="14.35",
    direction="支出",
    kind="还款",
    note="美团月付还款",
    bank_peer="",
  )
  purchase = replace(
    sample(MEITUAN, "退款", "15.00"),
    at=bank.at,
    amount=bank.amount,
    direction=bank.direction,
    number="虚构月付消费",
    method="美团月付",
    kind="支付",
    status="交易成功",
    transfer="",
  )
  repayment = replace(
    purchase,
    number="虚构月付还款",
    method=f"建设银行储蓄卡({bank.bank_account[-4:]})",
    kind="还款",
    transfer="美团月付",
  )

  args = await _review_book(mcp, {bank.method: "1003", purchase.method: "2002"})
  book = args["book"]
  purchase_id, repayment_id = await _seed_bill_rows(book, [purchase, repayment])
  vouchers = []
  if bank_arrival != "together":
    page = await _review_preview(mcp, args)
    by_id = {row["items"][0]["id"]: row for row in page["rows"]}
    assert by_id[purchase_id]["status"] == "ready"
    assert by_id[repayment_id]["status"] == "pending"
    tx = await _issue_one(mcp, args, page, post=bank_arrival == "after_post")
    if bank_arrival == "after_draft":
      vouchers.append(tx)
  (bank_id,) = await _seed_bill_rows(book, [bank])
  page = await _review_preview(mcp, args)
  by_id = {row["items"][0]["id"]: row for row in page["rows"]}
  assert (
    by_id[purchase_id]["status"]
    == {
      "together": "ready",
      "after_draft": "draft",
      "after_post": "posted",
    }[bank_arrival]
  )
  assert by_id[bank_id]["status"] == "ready"
  assert {item["id"] for item in by_id[bank_id]["items"]} == {bank_id, repayment_id}
  assert all(not row["duplicates"] for row in page["rows"])
  result = await _review_generate(mcp, args, page)
  assert len(result["drafts"]) == (2 if bank_arrival == "together" else 1)
  vouchers.extend(draft["id"] for draft in result["drafts"])
  batch = {"book": book, "vouchers": vouchers}
  assert (await mcp.action("accounting_bill_post", **batch))["posted"] == len(vouchers)
  balances = await mcp.query("accounting_balances", book=book)
  closing = {row["code"]: Decimal(row["closing"]) for row in balances["rows"]}
  assert (closing["1003"], closing["2002"], closing["5001"]) == (
    -Decimal(bank.amount),
    Decimal("0"),
    Decimal(bank.amount),
  )


@pytest.mark.database
@pytest.mark.parametrize("decision", ["overrides", "transfer_accounts"])
async def test_posted_transfer_does_not_need_previous_decision(mcp, decision):
  bank = sample(BANK_A, "转账支取", "100.00")

  args = await _review_book(mcp, {bank.method: "1002"})
  book = args["book"]
  chart = await _chart(mcp, book)
  (bank_id,) = await _seed_bill_rows(book, [bank])
  assert (await _review_preview(mcp, args))["rows"][0]["status"] == "pending"
  category = chart["5002" if decision == "overrides" else "1004"]
  reviewed = {**args, decision: {bank_id: category}}
  tx = await _issue_one(mcp, reviewed, post=True)
  for fresh in [args, {"book": book, "detail": True, "status": "all"}]:
    (row,) = (await _review_preview(mcp, fresh))["rows"]
    assert row["status"] == "posted" and row["voucher"] == tx
    assert not row["differences"] and not row["reason"]
