"""Personal bill format and reconciliation acceptance using fictional exports."""

import asyncio
import base64
import csv
import os
import re
from dataclasses import replace
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from pyzipper import WZ_AES, AESZipFile

from app.middleware import create_peer_jwt
from app.settings import settings
from extensions.accounting.bill_formats import BillError, CCB_CORPORATE, parse_statement
from extensions.accounting.bill_matching import (
  BankPeriod,
  Item,
  bank_accounts,
  flow,
  ignored,
  manual_groups,
  reconcile,
)
from extensions.mail.resolver import MailMimePartResolver
from extensions.mail.schema import CanonicalMimePart
from inkcre_core.business.info_base.files import store_file
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm
from tests.extension_program.harness import ACTION, serve_extension

SAMPLES = Path(__file__).parent / "fixtures" / "bills"
WECHAT = "wechat_sample.xlsx"
ALIPAY = "alipay_sample.csv"
MEITUAN = "meituan_sample.csv"
BANK_A = "ccb_account_a_sample.xls"
BANK_B = "ccb_account_b_sample.xls"


def _fixture(name: str) -> bytes:
  return (SAMPLES / name).read_bytes()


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
def test_large_corporate_import_uses_core_file_bound(async_runner, monkeypatch):
  async def exercise():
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
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {"建行账户(00001)": "1002"})
      request = {"book": args["book"], "file": file.id}
      receipt = await mcp.action(f"accounting_bill_import({request!r})")
      assert receipt["added"] == 5001 and receipt["closing_balance"] == "5001.00"
      summary = await _review_preview(mcp, {**args, "detail": False})
      assert summary["total"] == 5001

  async_runner.run(exercise())


@pytest.mark.database
def test_corporate_files_coverage_and_split_matches(async_runner, monkeypatch):
  async def exercise(mcp):
    mcp.grant(write=True)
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
    empty_args = {"book": book, "file": files[3].id}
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
      item["corporate_reference"]: item["id"]
      for row in page["rows"]
      for item in row["items"]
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
    (draft,) = (
      await _review_generate(mcp, selected, await _review_preview(mcp, selected))
    )["drafts"]
    assert set(draft["evidence"]) == {one, *two}
    (reviewed,) = (await _review_preview(mcp, args))["rows"]
    assert reviewed["status"] == "draft" and reviewed["voucher"] == draft["id"]

  async def scenario():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await exercise(mcp)

  async_runner.run(scenario())


def test_formats_validate_before_reconciling():
  statements = [
    parse_statement(_fixture(name)) for name in (WECHAT, ALIPAY, MEITUAN, BANK_A, BANK_B)
  ]
  assert [len(statement.rows) for statement in statements] == [11, 10, 8, 15, 5]
  rows = [row for statement in statements for row in statement.rows]
  items = [Item(index, row) for index, row in enumerate(rows, 1)]
  coverage = [
    BankPeriod(s.source, s.bank_account, s.start, s.end)
    for s in statements
    if s.bank_account
  ]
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
    _fixture(ALIPAY).decode("gb18030").replace("等待确认收货", "未知状态").encode("gb18030")
  )
  with pytest.raises(BillError, match="未知状态"):
    parse_statement(unknown)
  wrong_total = _fixture(ALIPAY).replace(b"7.50", b"7.51", 1)
  with pytest.raises(BillError, match="支出金额不符"):
    parse_statement(wrong_total)


def test_manual_group_can_be_reconciled_twice_with_merchant_details():
  statements = [
    parse_statement(_fixture(name)) for name in (WECHAT, ALIPAY, MEITUAN, BANK_A, BANK_B)
  ]
  rows = [row for statement in statements for row in statement.rows]
  items = [Item(index, row) for index, row in enumerate(rows, 1)]
  coverage = [
    BankPeriod(s.source, s.bank_account, s.start, s.end)
    for s in statements
    if s.bank_account
  ]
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


@pytest.mark.parametrize("summary", ["其他款项", "薪金报酬", "零钱提现", "新增摘要"])
def test_ccb_summary_is_descriptive_not_a_closed_enum(summary):
  raw = _fixture(BANK_A)
  original = parse_statement(raw)
  changed = raw.replace("转账支取".encode("utf-16le"), summary.encode("utf-16le"))
  statement = parse_statement(changed)
  (before,) = [r for r in original.rows if r.kind == "转账支取"]
  (after,) = [r for r in statement.rows if r.kind == summary]
  assert after.number != before.number
  assert flow(after) == flow(before) < 0
  assert statement.closing_balance == original.closing_balance

  blank = raw.replace("转账支取".encode("utf-16le"), "    ".encode("utf-16le"))
  with pytest.raises(BillError, match="建行摘要为空"):
    parse_statement(blank)


@pytest.mark.parametrize("discount", ["碰一下立减", "现金抵价券", "红包&优惠"])
def test_alipay_fully_discounted_purchase(discount):
  source = _fixture(ALIPAY).decode("gb18030")
  payment = "建设银行储蓄卡(1111)&碰一下立减"
  amended = source.replace(payment, discount)
  with pytest.raises(BillError, match="未知支付方式"):
    parse_statement(amended.encode("gb18030"))

  free = amended.replace("支出：7笔 77.64元", "支出：7笔 58.84元").replace(
    "支出,18.80,", "支出,0.00,"
  )
  statement = parse_statement(free.encode("gb18030"))
  assert len(statement.rows) == 10
  (row,) = [row for row in statement.rows if not row.value]
  assert not row.method and ignored(row)
  with pytest.raises(BillError, match="未知支付方式"):
    parse_statement(free.replace(discount, "未知渠道").encode("gb18030"))


def test_bank_balance_chain_and_alipay_partial_refund():
  bank = _fixture(BANK_A).replace(b"5,987.66", b"5,987.67", 1)
  with pytest.raises(BillError, match="余额链不符"):
    parse_statement(bank)
  alipay = _fixture(ALIPAY).decode("gb18030")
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
  platform = parse_statement(_fixture(WECHAT)).rows[7]
  bank = parse_statement(_fixture(BANK_A)).rows[8]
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
    archive.writestr("文件夹/微信明细.xlsx", _fixture(WECHAT))
    archive.writestr("文件夹/建行明细.xls", _fixture(BANK_A))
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
  classic = unzip(_fixture("classic.zip"), b"fictional-classic-password")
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


def test_date_only_export_period_is_not_the_transaction_range():
  statement = parse_statement(_fixture(MEITUAN))
  assert (statement.start, statement.end) == ("2031-06-01", "2031-07-01")
  assert statement.exported_at == "2031-07-01T10:00:00+08:00"
  assert max(row.day for row in statement.rows) < statement.end


def _meituan_overlap() -> bytes:
  text = _fixture(MEITUAN).decode("utf-8-sig")
  preface, header_and_rows = text.split("交易创建时间,", 1)
  header, *rows = header_and_rows.splitlines()
  preface = re.sub(r"共：\d+笔记录", "共：1笔记录", preface)
  preface = re.sub(r"支出：.*", "支出：1笔 1.50元", preface)
  preface = re.sub(r"收入：.*", "收入：0笔 0.00元", preface)
  # The last record in the first statement is repeated at the new export boundary.
  return (preface + "交易创建时间," + header + "\r\n" + rows[-1] + "\r\n").encode(
    "utf-8-sig"
  )


@pytest.mark.database
def test_zip_bills_to_posted_vouchers(async_runner, monkeypatch, caplog):
  async def exercise():
    monkeypatch.setattr(
      ResolverManager, "RESOLVER_CLS", ResolverManager.RESOLVER_CLS.copy()
    )
    ResolverManager.register_resolver(MailMimePartResolver)
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await _journey(mcp, caplog)

  async_runner.run(exercise())


@pytest.mark.database
def test_large_attachment_read_keeps_file_metadata(async_runner, monkeypatch):
  async def exercise():
    monkeypatch.setattr(
      ResolverManager, "RESOLVER_CLS", ResolverManager.RESOLVER_CLS.copy()
    )
    ResolverManager.register_resolver(MailMimePartResolver)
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

    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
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
      resource = await mcp.client.read_resource(child["solved_content"]["resource"])
      assert resource.contents[0].model_dump()["text"] == body

  async_runner.run(exercise())


async def _upload_alipay():
  from run import core_router

  api_app = FastAPI()
  api_app.include_router(core_router)

  raw = _fixture(ALIPAY)
  name = f"虚构支付宝账单-{uuid4()}.csv"
  headers = {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
  async with httpx.AsyncClient(
    transport=httpx.ASGITransport(app=api_app), base_url="http://test"
  ) as rest:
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


async def _journey(mcp, caplog):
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
    meituan = await store_file(graph, _fixture(MEITUAN), "随意命名.data")
    bank_b = await store_file(graph, _fixture(BANK_B), "随意命名.data")
    overlap = await store_file(graph, _meituan_overlap(), "相邻美团账单.csv")
    broken = await store_file(
      graph, _fixture(ALIPAY).replace(b"7.50", b"7.51", 1), "false.xlsx"
    )
  assert attachment.id and ambiguous.id and archive.id and broken.id and bill_attachment.id
  script = f'core_extract_zip({{"file": {attachment.id}}})'
  unfetched = await action(script, error=True)
  assert (
    f'read_blocks with {{"blocks": [{attachment.id}], "content": "solved"}}'
    in unfetched["message"]
  )
  async with graph_uow() as graph:
    await graph.relations.create(attachment.id, archive.id, "content")
    await graph.relations.create(bill_attachment.id, alipay, "content")
    await graph.relations.create(ambiguous.id, archive.id, "content")
    await graph.relations.create(ambiguous.id, broken.id, "content")
  multiple = await action(f'core_extract_zip({{"file": {ambiguous.id}}})', error=True)
  assert "multiple files" in multiple["message"]
  assert all(str(i) in multiple["message"] for i in (archive.id, broken.id))
  read = await mcp.client.call_tool("read_blocks", {"blocks": [attachment.id, archive.id]})
  assert not read.is_error and read.structured_content is not None
  assert [item.type for item in read.content] == ["text"]
  attachment_read, file_read = read.structured_content["results"]
  assert attachment_read["content"]["content"]["block"]["id"] == archive.id
  assert file_read["file_metadata"]["filename"] == "示例加密文件.zip"
  uri = attachment_read["content"]["content"]["solved_content"]["content"]["resource"]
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
  assert await action(f'core_extract_zip({{"file": {archive.id}}})') == extraction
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
    name = f"{name} {uuid4()}"
    result = await action(f"accounting_create_personal_book({{'name': {name!r}}})")
    book = result["id"]
    args = {"book": book}
    chart = {
      row["code"]: row["id"] for row in await query(f"accounting_accounts({args!r})")
    }
    reports = []
    for identity in files:
      reports.append(
        await action(f"accounting_bill_import({{**{args!r}, 'file': {identity}}})")
      )
    bank_a_method = next(
      method
      for report in reports
      for method in report["methods"]
      if method.startswith("建行账户(") and method.endswith("1111)")
    )
    bank_b_method = next(
      method
      for report in reports
      for method in report["methods"]
      if method.startswith("建行账户(") and method.endswith("2222)")
    )
    codes = {
      bank_a_method: "1002",
      bank_b_method: "1003",
      "建设银行储蓄卡(1111)": "1002",
      "建设银行储蓄卡(2222)": "1003",
      "中国银行储蓄卡(3333)": "1008",
      "零钱": "1004",
      "支付宝余额": "1006",
      "美团月付": "2002",
    }
    mapping = {method: chart[code] for method, code in codes.items()}
    await action(f"accounting_bill_map({{**{args!r}, 'methods': {mapping!r}}})")
    return book, chart, reports

  files = [members[0]["id"], members[1]["id"], bill_attachment.id, meituan.id, bank_b.id]
  book, chart, reports = await prepare_book("虚构账簿", files)
  assert [report["added"] for report in reports] == [11, 15, 10, 8, 5]
  assert reports[2]["file"] == alipay
  retry = await action(f'accounting_bill_import({{"book": {book}, "file": {alipay}}})')
  assert retry["duplicates"] == 10 and retry["added"] == 0

  rejected = await action(
    f"accounting_bill_import({{'book': {book}, 'file': {broken.id}}})", error=True
  )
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
  page = await query(f"accounting_bill_preview({args!r})")
  second, second_chart, _ = await prepare_book("倒序虚构账簿", files[::-1])
  second_page = await query(
    f"accounting_bill_preview({preview_args(second, second_chart)!r})"
  )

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
  generated = await action(
    f"accounting_bill_generate({{**{args!r}, 'token': {page['token']!r}}})"
  )
  draft_ids = [row["id"] for row in generated["drafts"]]
  assert len(draft_ids) == sum(row["status"] == "ready" for row in page["rows"])
  assert not generated["linked"]
  for tx in draft_ids:
    posted = await action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
    assert posted["state"] == "posted"

  balances = await query(f"accounting_balances({{'book': {book}}})")
  by_code = {row["code"]: Decimal(row["closing"]) for row in balances["rows"]}
  for code, name in [("1002", BANK_A), ("1003", BANK_B)]:
    rows = parse_statement(_fixture(name)).rows
    assert by_code[code] == sum(
      (row.value if row.direction == "收入" else -row.value for row in rows), Decimal(0)
    )

  for identity in files:
    repeated = await action(
      f"accounting_bill_import({{'book': {book}, 'file': {identity}}})"
    )
    assert repeated["added"] == 0 and repeated["count"] == repeated["duplicates"]
  adjacent = await action(
    f"accounting_bill_import({{'book': {book}, 'file': {overlap.id}}})"
  )
  assert adjacent["added"] == 0 and adjacent["duplicates"] == 1
  repeated = await query(f"accounting_bill_preview({args!r})")
  assert repeated["total"] == page["total"]
  assert all(row["status"] != "ready" for row in repeated["rows"])
  assert await query(f"accounting_balances({{'book': {book}}})") == balances

  async def native(tool, **args):
    result = await mcp.client.call_tool(tool, args)
    assert not result.is_error, result
    return result.structured_content["results"][0]

  async def read(identity):
    return (await native("read_blocks", blocks=[identity]))["content"]

  draft = next(
    draft
    for draft in generated["drafts"]
    if set(draft["evidence"]) == set(fees["evidence"])
  )
  voucher = await read(draft["id"])
  row = next(item for item in page["rows"] if item["proposal"] == fees)
  wechat_id = next(item["id"] for item in row["items"] if item["source"] == "wechat")
  assert wechat_id in voucher["evidence"]
  bill_row = await read(wechat_id)
  assert any(
    link["relation"] == "bill_file" and link["id"] == members[0]["id"]
    for link in bill_row["links"]
  )
  member = await native(
    "expand_entities", entities=[f"block:{members[0]['id']}"], direction="out"
  )
  assert any(
    rel["content"] == "core.zip.member" and rel["to_block_id"] == archive.id
    for rel in member["graph"]["relations"]
  )


@pytest.mark.database
def test_late_bank_file_adds_evidence_to_posted_voucher(async_runner, monkeypatch):
  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      await _late_bank(mcp)

  async_runner.run(exercise())


async def _late_bank(mcp):
  query, action = mcp.query, mcp.action
  async with graph_uow() as graph:
    platform = await store_file(graph, _fixture(WECHAT), "虚构平台明细")
    bank = await store_file(graph, _fixture(BANK_B), "虚构银行明细")
  result = await action(
    f'accounting_create_personal_book({{"name": "补导对账验收 {uuid4()}"}})'
  )
  book = result["id"]
  chart = {
    row["code"]: row["id"]
    for row in await query(f"accounting_accounts({{'book': {book}}})")
  }
  await action(f"accounting_bill_import({{'book': {book}, 'file': {platform.id}}})")
  methods = {"建设银行储蓄卡(2222)": chart["1003"], "零钱": chart["1004"]}
  await action(f"accounting_bill_map({{'book': {book}, 'methods': {methods!r}}})")
  day = {"book": book, "detail": True, "start": "2031-06-09", "end": "2031-06-09"}
  result = await query(f"accounting_bill_preview({day!r})")
  (item,) = [
    item for row in result["rows"] for item in row["items"] if item["name"] == "示例双人餐"
  ]
  args = {**day, "rows": [item["id"]], "overrides": {item["id"]: chart["5001"]}}
  before = await query(f"accounting_bill_preview({args!r})")
  assert before["rows"][0]["status"] == "ready"
  draft = await action(
    f"accounting_bill_generate({{**{args!r}, 'token': {before['token']!r}}})"
  )
  tx = draft["drafts"][0]["id"]
  await action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
  balances = await query(f"accounting_balances({{'book': {book}}})")

  await action(f"accounting_bill_import({{'book': {book}, 'file': {bank.id}}})")
  after = await query(f"accounting_bill_preview({args!r})")
  assert after["rows"][0]["status"] == "link" and after["rows"][0]["voucher"] == tx
  stale = await action(
    f"accounting_bill_generate({{**{args!r}, 'token': {before['token']!r}}})", error=True
  )
  assert "预览内容已变" in stale["message"]
  linked = await action(
    f"accounting_bill_generate({{**{args!r}, 'token': {after['token']!r}}})"
  )
  assert linked == {"drafts": [], "linked": [tx]}
  assert await query(f"accounting_balances({{'book': {book}}})") == balances
  voucher = await query(f"accounting_voucher({{'book': {book}, 'tx': {tx}}})")
  assert len(voucher["evidence"]) == 2


@pytest.mark.database
@pytest.mark.skipif(
  os.getenv("INKCRE_MEASURE_BILLS") != "1", reason="opt-in 3500-row measurement"
)
def test_bill_scale_measurement(async_runner, monkeypatch):
  """One functional run at the stated size. Count statements at the DB boundary."""
  from time import perf_counter

  from openpyxl import Workbook  # pyrefly: ignore[untyped-import]
  from sqlalchemy import event

  from app.engine import ASYNC_DB_ENGINE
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

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      async with graph_uow() as graph:
        files = [
          await store_file(graph, statement(size, prefix), prefix)
          for size, prefix in [(2000, "假账单A"), (1500, "假账单B")]
        ]
      book = (await mcp.action('accounting_create_personal_book({"name": "3500行测量"})'))[
        "id"
      ]
      chart = {
        row["code"]: row["id"]
        for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
      }
      await mcp.action(
        f"accounting_bill_map({{'book': {book}, 'methods': {{'零钱': {chart['1004']}}}}})"
      )
      calls = 0

      def count(*_):
        nonlocal calls
        calls += 1

      async def measure(name, invoke, script):
        nonlocal calls
        calls = 0
        start = perf_counter()
        result = await invoke(script)
        elapsed = perf_counter() - start
        print(
          f"BILL_MEASURE {name} SQL={calls} local={elapsed:.3f}s "
          f"projected={elapsed + calls * 0.2:.3f}s"
        )
        assert elapsed + calls * 0.2 < 15
        return result

      engine = ASYNC_DB_ENGINE.sync_engine
      event.listen(engine, "before_cursor_execute", count)
      try:
        for file, size in zip(files, [2000, 1500], strict=True):
          receipt = await measure(
            f"import-{size}",
            mcp.action,
            f"accounting_bill_import({{'book': {book}, 'file': {file.id}}})",
          )
          assert receipt["added"] == size
        args = {"book": book, "status": "ready", "default_expense": chart["5001"]}
        page = await measure(
          "preview-3500", mcp.query, f"accounting_bill_preview({args!r})"
        )
        assert page["total"] == 3500
        from json import dumps

        payload = len(dumps(page, ensure_ascii=False).encode())
        token, generated, batches = page["token"], 0, 0
        while token:
          batch = await measure(
            f"generate-post-{batches + 1}",
            mcp.action,
            f"accounting_bill_generate({{**{args!r}, 'token': {token!r}, 'post': True}})",
          )
          batches += 1
          assert batch["generated"] == batch["posted"] == min(300, 3500 - generated)
          generated += batch["generated"]
          payload += len(dumps(batch, ensure_ascii=False).encode())
          token = batch["next_token"]
        assert (generated, batches) == (3500, 12)
        print(f"BILL_MEASURE review and generation payload={payload} bytes")
        assert payload < 300_000
        from extensions.accounting.graph import Graph, content

        async with graph_uow() as uow:
          vouchers = await Graph(uow).children(book, "transaction")
          assert sorted(content(block)["number"] for block in vouchers) == list(
            range(1, 3501)
          )
      finally:
        event.remove(engine, "before_cursor_execute", count)

  async_runner.run(exercise())


def test_sparse_xls_is_rejected_before_cells_are_materialized():
  from struct import pack

  raw = _fixture(BANK_A)
  cell = pack("<HHHH", 0xFD, 10, 4, 8)
  assert raw.count(cell) == 1
  for row, column in [(65500, 8), (4, 250)]:
    malformed = raw.replace(cell, pack("<HHHH", 0xFD, 10, row, column))
    with pytest.raises(BillError, match="工作表行列范围"):
      parse_statement(malformed)


def test_masked_bank_matching_and_unknown_wallet_funding():
  platform = parse_statement(_fixture(WECHAT)).rows[7]
  bank = parse_statement(_fixture(BANK_A)).rows[8]
  masked = replace(bank, note="***")
  grouped = reconcile([Item(1, platform), Item(2, masked)], {}, [])
  assert len(grouped) == 1 and "银行附言缺少渠道佐证" in grouped[0].inferred
  self_transfer = replace(masked, kind="转账支取", bank_peer="6200000000000002222")
  transfer_coverage = [
    BankPeriod("ccb", self_transfer.bank_peer, "2031-06-01", "2031-06-30")
  ]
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

  alipay = parse_statement(_fixture(ALIPAY))
  wallet = next(row for row in alipay.rows if row.transfer == "支付宝余额")
  recharge = next(
    row
    for row in parse_statement(_fixture(BANK_A)).rows
    if row.kind == "充值" and row.note.startswith("支付宝")
  )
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


async def _seed_bill_rows(book, rows):
  from dataclasses import asdict

  from extensions.accounting.graph import Graph, row_id

  async with graph_uow() as uow:
    graph = Graph(uow)
    blocks = await graph.add_many(
      "bill_row", [{**asdict(row), "key": row.key} for row in rows]
    )
    identities = [row_id(block) for block in blocks]
    await graph.links([(identity, book, "book") for identity in identities])
    return identities


async def _review_book(mcp, methods):
  arguments = {"name": f"审查复验 {uuid4()}"}
  book = (await mcp.action(f"accounting_create_personal_book({arguments!r})"))["id"]
  chart = {
    row["code"]: row["id"]
    for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
  }
  mapping = {method: chart[code] for method, code in methods.items()}
  await mcp.action(f"accounting_bill_map({{'book': {book}, 'methods': {mapping!r}}})")
  return {
    "book": book,
    "status": "all",
    "detail": True,
    "default_expense": chart["5001"],
    "default_income": chart["4003"],
  }


async def _review_preview(mcp, args):
  return await mcp.query(f"accounting_bill_preview({args!r})")


async def _review_generate(mcp, args, page):
  return await mcp.action(
    f"accounting_bill_generate({{**{args!r}, 'token': {page['token']!r}}})"
  )


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
@pytest.mark.parametrize("bank_first", [False, True])
def test_review_ambiguous_bank_keeps_existing_ownership(
  async_runner, monkeypatch, posted, bank_first
):
  platform = parse_statement(_fixture(WECHAT)).rows[7]
  bank = replace(parse_statement(_fixture(BANK_A)).rows[8], note="***")
  second = replace(platform, number="虚构同额交易二")

  async def scenario(mcp):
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
      page = await _review_preview(mcp, fixed)
      (created,) = (await _review_generate(mcp, fixed, page))["drafts"]
    else:
      fixed = {**args, "rows": [initial[0]]}
      (created,) = (await _review_generate(mcp, fixed, await _review_preview(mcp, fixed)))[
        "drafts"
      ]
    tx = created["id"]
    if posted:
      await mcp.action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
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
    separate["separate_from"] = {extra: [bank_id, *initial]}
    page = await _review_preview(mcp, separate)
    assert page["rows"][0]["status"] == "ready"
    assert len((await _review_generate(mcp, separate, page))["drafts"]) == 1
    assert all(
      row["status"] != "ready"
      for row in (await _review_preview(mcp, {**args, "rows": [extra]}))["rows"]
    )

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      await scenario(mcp)

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
@pytest.mark.parametrize("incoming_first", [False, True])
def test_review_transfer_single_side_and_legacy_classification(
  async_runner,
  monkeypatch,
  posted,
  incoming_first,
):
  outgoing = next(
    row for row in parse_statement(_fixture(BANK_A)).rows if row.kind == "转账支取"
  )
  incoming = next(
    row for row in parse_statement(_fixture(BANK_B)).rows if row.kind == "转账存入"
  )
  pair = [incoming, outgoing] if incoming_first else [outgoing, incoming]

  async def scenario(mcp):
    account_codes = {outgoing.method: "1002", incoming.method: "1003"}
    args = await _review_book(mcp, account_codes)
    book = args["book"]
    (row_id,) = await _seed_bill_rows(book, pair[:1])
    page = await _review_preview(mcp, args)
    assert page["rows"][0]["status"] == "ready"
    proposal = page["rows"][0]["proposal"]
    assert len({line["account_id"] for line in proposal["lines"]}) == 2
    assert args["default_expense"] not in {line["account_id"] for line in proposal["lines"]}
    (created,) = (await _review_generate(mcp, args, page))["drafts"]
    tx = created["id"]
    if posted:
      await mcp.action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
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
    (previous,) = (await _review_generate(mcp, explicit, first))["drafts"]
    old_tx = previous["id"]
    if posted:
      await mcp.action(f"accounting_post({{'book': {legacy_book}, 'tx': {old_tx}}})")
    (late_id,) = await _seed_bill_rows(legacy_book, pair[1:])
    other_account = next(
      row["id"]
      for row in await mcp.query(f"accounting_accounts({{'book': {legacy_book}}})")
      if row["code"] == account_codes[pair[1].method]
    )
    mapping = {pair[1].method: other_account}
    await mcp.action(
      f"accounting_bill_map({{'book': {legacy_book}, 'methods': {mapping!r}}})"
    )
    report = await _review_preview(mcp, {**legacy, "rows": [late_id]})
    (problem,) = report["rows"]
    assert problem["status"] == "pending" and problem["voucher"] == old_tx
    assert ("冲销" if posted else "删除草稿") in problem["reason"]
    if not posted:
      revision = dict(first["rows"][0]["proposal"])
      revision["lines"] = [{**line, "value": "99.00"} for line in revision["lines"]]
      edited = {"book": legacy_book, "tx": old_tx, "voucher": revision}
      await mcp.action(f"accounting_edit_draft({edited!r})")
      result = await mcp.action(
        f"accounting_post({{'book': {legacy_book}, 'tx': {old_tx}}})"
      )
      assert result["state"] == "posted"
      report = await _review_preview(mcp, {**legacy, "rows": [late_id]})
      assert report["rows"][0]["differences"][str(old_tx)]["actual_funds"]

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      await scenario(mcp)

  async_runner.run(exercise())


@pytest.mark.database
def test_bill_order_preserves_funds_and_classification(async_runner, monkeypatch):
  wx = parse_statement(_fixture(WECHAT)).rows
  ali = parse_statement(_fixture(ALIPAY)).rows
  bank_a = parse_statement(_fixture(BANK_A)).rows
  bank_b = parse_statement(_fixture(BANK_B)).rows
  mapped = replace(
    next(row for row in wx if row.method == "建设银行储蓄卡(2222)"), party="美团"
  )
  masked = next(
    row for row in bank_b if row.day == mapped.day and row.value == mapped.value
  )
  detail = replace(
    next(
      row for row in parse_statement(_fixture(MEITUAN)).rows if row.method == "微信支付"
    ),
    at=mapped.at,
    amount=mapped.amount,
    direction=mapped.direction,
    name="虚构美团订单",
  )
  source_transfer = next(row for row in bank_a if row.kind == "转账支取")
  target_transfer = next(row for row in bank_b if row.kind == "转账存入")
  combined_bank = next(
    row for row in bank_a if row.note.startswith("支付宝") and row.value == Decimal("12.50")
  )
  orders = [row for row in ali if row.day == combined_bank.day and row.direction == "支出"]
  assert len(orders) == 2 and sum(row.value for row in orders) == combined_bank.value
  recharge = next(
    row for row in bank_a if row.kind == "充值" and row.note.startswith("支付宝")
  )
  wallet = next(row for row in ali if row.transfer == "支付宝余额")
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

  async def apply(mcp, args):
    page = await _review_preview(mcp, args)
    result = await _review_generate(mcp, args, page)
    batch = {"book": args["book"], "start": "2031-06-01", "end": "2031-06-30"}
    await mcp.action(f"accounting_bill_post({batch!r})")
    return result

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      outcomes = []
      modes = [
        "all",
        "reverse",
        "bank_a",
        "bank_b",
        "platform",
        "platform_a",
        "platform_b",
        "drafts",
        "banks",
        "merchant",
      ]
      for mode in modes:
        args = await _review_book(mcp, methods)
        book = args["book"]
        if mode.startswith("platform") or mode == "drafts":
          await _seed_bill_rows(book, platforms)
          if mode == "platform_a":
            await _seed_bill_rows(book, banks_a)
          if mode == "platform_b":
            await _seed_bill_rows(book, banks_b)
          if mode == "drafts":
            await _review_generate(mcp, args, await _review_preview(mcp, args))
          else:
            await apply(mcp, args)
          if mode != "platform_b":
            await _seed_bill_rows(book, banks_b)
          if mode != "platform_a":
            a = await _seed_bill_rows(book, banks_a)
            preview = await _review_preview(mcp, args)
            (shared,) = [row for row in preview["rows"] if row["shared_attach"]]
            assert list(shared["shared_attach"].values()) == [[a[1]], [a[1]]]
        elif mode in {"bank_a", "bank_b", "banks"}:
          if mode != "bank_a":
            await _seed_bill_rows(book, banks_b)
          if mode != "bank_b":
            await _seed_bill_rows(book, banks_a)
          await apply(mcp, args)
          if mode == "bank_a":
            await _seed_bill_rows(book, banks_b)
          if mode == "bank_b":
            await _seed_bill_rows(book, banks_a)
          await _seed_bill_rows(book, platforms)
        elif mode == "merchant":
          (merchant_id,) = await _seed_bill_rows(book, [detail])
          account = next(
            row["id"]
            for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
            if row["code"] == "1003"
          )
          await apply(
            mcp,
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
          assert candidate["duplicates"][0]["vouchers"]
          await _seed_bill_rows(book, platforms[:-1])
        else:
          all_rows = platforms + banks_a + banks_b
          await _seed_bill_rows(book, all_rows if mode == "all" else all_rows[::-1])
        await apply(mcp, args)
        remaining = await _review_preview(mcp, args)
        assert not [row for row in remaining["rows"] if row["status"] != "posted"], (
          remaining
        )
        balances = await mcp.query(f"accounting_balances({{'book': {book}}})")
        outcomes.append({row["code"]: row["closing"] for row in balances["rows"]})

      assert outcomes[1:] == [outcomes[0]] * (len(modes) - 1)
      for code, rows in [("1002", banks_a), ("1003", banks_b)]:
        assert Decimal(outcomes[0][code]) == sum(flow(row) for row in rows)
      assert Decimal(outcomes[0]["1005"]) == Decimal("-27")
      assert Decimal(outcomes[0]["1007"]) == Decimal("4")
      assert Decimal(outcomes[0]["4003"]) == Decimal("0")

  async_runner.run(exercise())


@pytest.mark.database
def test_compact_bill_summary_and_bulk_decisions(async_runner, monkeypatch):
  merchant = next(
    row
    for row in parse_statement(_fixture(MEITUAN)).rows
    if row.method == "微信支付" and row.direction == "支出"
  )
  second = replace(merchant, number="虚构忽略项", name="虚构忽略项")
  alipay = next(
    row
    for row in parse_statement(_fixture(ALIPAY)).rows
    if row.direction == "支出" and not row.mixed and row.status != "交易关闭"
  )
  empty = replace(alipay, number="虚构未指明付款", method="")

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {})
      book = args["book"]
      _, ignored_id, empty_id = await _seed_bill_rows(book, [merchant, second, empty])
      chart = {
        row["code"]: row["id"]
        for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
      }
      summary = await mcp.query(f"accounting_bill_preview({{'book': {book}}})")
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
      page = await _review_preview(mcp, chosen)
      assert {row["status"] for row in page["rows"]} == {"ignored", "ready"}
      result = await _review_generate(mcp, chosen, page)
      assert len(result["drafts"]) == 2
      assert any(
        row["status"] == "ignored" and row["items"][0]["id"] == ignored_id
        for row in (await _review_preview(mcp, args))["rows"]
      )
      batch = {"book": book, "vouchers": [item["id"] for item in result["drafts"]]}
      assert (await mcp.action(f"accounting_bill_post({batch!r})"))["posted"] == 2
      restore = {**args, "rows": [ignored_id], "restore": [ignored_id]}
      await _review_generate(mcp, restore, await _review_preview(mcp, restore))
      restored = await _review_preview(mcp, {**args, "rows": [ignored_id]})
      assert restored["rows"][0]["status"] == "pending"

  async_runner.run(exercise())


def test_alipay_pocket_direction_is_taken_from_the_transfer():
  from extensions.accounting.bill_formats import _alipay
  from extensions.accounting.bill_matching import flow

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
def test_latest_bill_status_keeps_export_provenance(async_runner, monkeypatch):
  text = _fixture(ALIPAY).decode("gb18030")
  original = parse_statement(_fixture(ALIPAY))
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

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      async with graph_uow() as graph:
        old = await store_file(graph, _fixture(ALIPAY), "旧支付宝样本")
        new = await store_file(graph, newer, "新支付宝样本")
      for files in [(old, new), (new, old)]:
        args = await _review_book(mcp, {})
        book = args["book"]
        for file in files:
          await mcp.action(f"accounting_bill_import({{'book': {book}, 'file': {file.id}}})")
        page = await _review_preview(mcp, args)
        assert any(
          item["name"] == target.name
          and item["status"] == "支付成功"
          and item["status_file"] == new.id
          for group in page["rows"]
          for item in group["items"]
        )

  async_runner.run(exercise())


@pytest.mark.database
def test_shared_debit_releases_only_reversed_order(async_runner, monkeypatch):
  bank = next(
    row
    for row in parse_statement(_fixture(BANK_A)).rows
    if row.note.startswith("支付宝") and row.value == Decimal("12.50")
  )
  orders = [
    row
    for row in parse_statement(_fixture(ALIPAY)).rows
    if row.day == bank.day and row.direction == "支出"
  ]

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {orders[0].method: "1002", bank.method: "1002"})
      book = args["book"]
      identities = await _seed_bill_rows(book, orders)
      result = await _review_generate(mcp, args, await _review_preview(mcp, args))
      for item in result["drafts"]:
        await mcp.action(f"accounting_post({{'book': {book}, 'tx': {item['id']}}})")
      (bank_id,) = await _seed_bill_rows(book, [bank])
      await _review_generate(mcp, args, await _review_preview(mcp, args))
      different_category = next(
        account["id"]
        for account in await mcp.query(f"accounting_accounts({{'book': {book}}})")
        if account["code"] == "5002"
      )
      (complete,) = (
        await _review_preview(mcp, {**args, "default_expense": different_category})
      )["rows"]
      assert complete["status"] == "posted" and not complete["differences"]
      assert set(complete["vouchers"]) == {item["id"] for item in result["drafts"]}
      old = result["drafts"][0]
      survivor = result["drafts"][1]
      request = {
        "book": book,
        "tx": old["id"],
        "body": {"date": bank.day, "reason": "重建一笔订单"},
      }
      await mcp.action(f"accounting_reverse({request!r})")
      (row,) = (page := await _review_preview(mcp, args))["rows"]
      assert row["status"] == "ready"
      assert row["vouchers"] == [survivor["id"]]
      (new,) = (await _review_generate(mcp, args, page))["drafts"]
      assert set(new["evidence"]) == {old["evidence"][0], bank_id}
      await mcp.action(f"accounting_post({{'book': {book}, 'tx': {new['id']}}})")
      assert (await _review_preview(mcp, args))["rows"][0]["status"] == "posted"
      assert len(identities) == 2

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("posted", [False, True])
def test_mixed_payment_does_not_reuse_a_booked_bank_line(async_runner, monkeypatch, posted):
  order = next(
    row
    for row in parse_statement(_fixture(ALIPAY)).rows
    if row.direction == "支出" and row.method == "建设银行储蓄卡(1111)"
  )
  bank = next(
    row
    for row in parse_statement(_fixture(BANK_A)).rows
    if row.note.startswith("支付宝") and row.direction == "支出"
  )
  bank = replace(bank, at=order.at, amount="3.00", kind="消费")
  order = replace(order, amount="8.00", mixed=True)

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(
        mcp,
        {
          order.method: "1002",
          bank.method: "1002",
          "支付宝余额": "1006",
        },
      )
      book = args["book"]
      (bank_id,) = await _seed_bill_rows(book, [bank])
      initial = await _review_preview(mcp, args)
      (old,) = (await _review_generate(mcp, args, initial))["drafts"]
      if posted:
        await mcp.action(f"accounting_post({{'book': {book}, 'tx': {old['id']}}})")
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
        f"accounting_create_draft({{'book': {book}, 'voucher': {voucher!r}}})", error=True
      )
      assert "账单行已由有效凭证引用" in result["message"]

  async_runner.run(exercise())


@pytest.mark.database
def test_summary_token_covers_unseen_rows_and_continues(async_runner, monkeypatch):
  order = next(
    row for row in parse_statement(_fixture(WECHAT)).rows if row.method == "零钱"
  )

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = {
        **await _review_book(mcp, {"零钱": "1004"}),
        "detail": False,
        "status": "ready",
      }
      await _seed_bill_rows(args["book"], [replace(order, number=str(n)) for n in range(3)])
      review = await _review_preview(mcp, args)
      await _seed_bill_rows(args["book"], [replace(order, number="未复核的第四行")])
      stale = {**args, "token": review["token"], "batch_size": 1}
      error = await mcp.action(f"accounting_bill_generate({stale!r})", error=True)
      assert "预览内容已变" in error["message"]
      fresh = await _review_preview(mcp, args)
      token = fresh["token"]
      for size, remaining in [(2, True), (2, False)]:
        batch = {**args, "token": token, "batch_size": 2, "post": True}
        applied = await mcp.action(f"accounting_bill_generate({batch!r})")
        assert applied["generated"] == applied["posted"] == size
        token = applied["next_token"]
        assert bool(token) == remaining

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("first", ["funds", "merchant_draft", "merchant_posted"])
def test_merchant_review_finds_same_amount_on_other_accounts(
  async_runner, monkeypatch, first
):
  platform = replace(
    parse_statement(_fixture(WECHAT)).rows[7],
    name="虚构平台流水",
    party="虚构对方",
    kind="商户消费",
  )
  bank = parse_statement(_fixture(BANK_A)).rows[8]
  merchant = replace(
    next(
      row for row in parse_statement(_fixture(MEITUAN)).rows if row.method == "微信支付"
    ),
    at=platform.at,
    amount=platform.amount,
    direction=platform.direction,
  )

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {platform.method: "1002", bank.method: "1002"})
      book = args["book"]
      chart = {
        row["code"]: row["id"]
        for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
      }
      (merchant_id,) = await _seed_bill_rows(book, [merchant])
      standalone = {
        **args,
        "rows": [merchant_id],
        "independent": [merchant_id],
        "funding_accounts": {merchant_id: chart["1004"]},
      }
      merchant_tx = None
      if first != "funds":
        (entry,) = (
          await _review_generate(mcp, standalone, await _review_preview(mcp, standalone))
        )["drafts"]
        merchant_tx = entry["id"]
        if first == "merchant_posted":
          await mcp.action(f"accounting_post({{'book': {book}, 'tx': {merchant_tx}}})")

      (bank_id,) = await _seed_bill_rows(book, [bank])
      funds = {**args, "rows": [bank_id]}
      page = await _review_preview(mcp, funds)
      if merchant_tx is not None:
        (suspect,) = page["rows"]
        assert suspect["status"] == "pending"
        assert suspect["duplicates"] == [{"row": merchant_id, "vouchers": [merchant_tx]}]
        assert not (await _review_generate(mcp, funds, page))["drafts"]
        if first == "merchant_draft":
          rejected = await mcp.action(
            f"accounting_post({{'book': {book}, 'tx': {merchant_tx}}})", error=True
          )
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
      (entry,) = (await _review_generate(mcp, funds, page))["drafts"]
      tx = entry["id"]
      await mcp.action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
      (platform_id,) = await _seed_bill_rows(book, [platform])
      (suspect,) = (await _review_preview(mcp, standalone))["rows"]
      assert {peer["row"]: peer["vouchers"] for peer in suspect["duplicates"]} == {
        bank_id: [tx],
        platform_id: [],
      }
      standalone["separate_from"] = {merchant_id: [bank_id]}
      (partial,) = (await _review_preview(mcp, standalone))["rows"]
      assert partial["status"] == "pending"
      assert partial["duplicates"] == [{"row": platform_id, "vouchers": []}]
      standalone["separate_from"][merchant_id].append(platform_id)
      confirmed = await _review_preview(mcp, standalone)
      assert confirmed["rows"][0]["status"] == "ready"
      assert len((await _review_generate(mcp, standalone, confirmed))["drafts"]) == 1

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("bank_arrival", ["together", "after_draft", "after_post"])
def test_meituan_credit_purchase_and_repayment_are_distinct(
  async_runner, monkeypatch, bank_arrival
):
  bank = replace(
    parse_statement(_fixture(BANK_B)).rows[0],
    amount="14.35",
    direction="支出",
    kind="还款",
    note="美团月付还款",
    bank_peer="",
  )
  purchase = replace(
    parse_statement(_fixture(MEITUAN)).rows[0],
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

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {bank.method: "1003", purchase.method: "2002"})
      book = args["book"]
      purchase_id, repayment_id = await _seed_bill_rows(book, [purchase, repayment])
      vouchers = []
      if bank_arrival != "together":
        page = await _review_preview(mcp, args)
        by_id = {row["items"][0]["id"]: row for row in page["rows"]}
        assert by_id[purchase_id]["status"] == "ready"
        assert by_id[repayment_id]["status"] == "pending"
        (draft,) = (await _review_generate(mcp, args, page))["drafts"]
        if bank_arrival == "after_post":
          tx = draft["id"]
          await mcp.action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
        else:
          vouchers.append(draft["id"])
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
      assert (await mcp.action(f"accounting_bill_post({batch!r})"))["posted"] == len(
        vouchers
      )
      balances = await mcp.query(f"accounting_balances({{'book': {book}}})")
      closing = {row["code"]: Decimal(row["closing"]) for row in balances["rows"]}
      assert (closing["1003"], closing["2002"], closing["5001"]) == (
        -Decimal(bank.amount),
        Decimal("0"),
        Decimal(bank.amount),
      )

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("decision", ["overrides", "transfer_accounts"])
def test_posted_transfer_does_not_need_previous_decision(
  async_runner, monkeypatch, decision
):
  bank = next(
    row for row in parse_statement(_fixture(BANK_A)).rows if row.kind == "转账支取"
  )

  async def exercise():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {bank.method: "1002"})
      book = args["book"]
      chart = {
        row["code"]: row["id"]
        for row in await mcp.query(f"accounting_accounts({{'book': {book}}})")
      }
      (bank_id,) = await _seed_bill_rows(book, [bank])
      assert (await _review_preview(mcp, args))["rows"][0]["status"] == "pending"
      category = chart["5002" if decision == "overrides" else "1004"]
      reviewed = {**args, decision: {bank_id: category}}
      (entry,) = (
        await _review_generate(mcp, reviewed, await _review_preview(mcp, reviewed))
      )["drafts"]
      tx = entry["id"]
      await mcp.action(f"accounting_post({{'book': {book}, 'tx': {tx}}})")
      for fresh in [args, {"book": book, "detail": True, "status": "all"}]:
        (row,) = (await _review_preview(mcp, fresh))["rows"]
        assert row["status"] == "posted" and row["voucher"] == tx
        assert not row["differences"] and not row["reason"]

  async_runner.run(exercise())


@pytest.mark.database
@pytest.mark.parametrize("masked_first", [True, False])
def test_overlap_enriches_only_unique_bank_notes(async_runner, monkeypatch, masked_first):
  from extensions.accounting import bills
  from extensions.accounting.graph import Graph, content

  sample = parse_statement(_fixture(BANK_A))
  plain = replace(sample.rows[8], note="美团支付")
  masked = replace(plain, number="masked", note="***")
  first, second = (masked, plain) if masked_first else (plain, masked)

  async def run():
    async with graph_uow() as uow:
      files = [await store_file(uow, _fixture(BANK_A), f"重合核对{i}") for i in range(4)]
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      book = (await _review_book(mcp, {plain.method: "1002"}))["book"]

      async def import_rows(index, rows):
        monkeypatch.setattr(
          bills, "parse_statement", lambda raw: replace(sample, rows=rows)
        )
        return await mcp.action(
          f"accounting_bill_import({{'book':{book},'file':{files[index].id}}})"
        )

      assert (await import_rows(0, [first]))["added"] == 1
      assert (await import_rows(1, [second]))["duplicates"] == 1
      assert (await import_rows(2, [plain]))["duplicates"] == 1
      async with graph_uow() as uow:
        graph = Graph(uow)
        (row,) = await graph.children(book, "bill_row")
        assert content(row)["key"] == first.key
        assert content(row)["note"] == plain.note
        assert row.id is not None
        assert {r.to_ for r in await graph.outgoing([row.id], "bill_file")} == {
          f.id for f in files[:3]
        }
      # Two possible counterparts cannot be merged just by matching the funds.
      assert (
        await import_rows(3, [replace(masked, number="a"), replace(masked, number="b")])
      )["added"] == 2

  async_runner.run(run())


@pytest.mark.database
def test_link_preserves_authored_memo_and_checks_match_direction(async_runner, monkeypatch):
  bank = replace(parse_statement(_fixture(BANK_A)).rows[8], note="***")
  platform = parse_statement(_fixture(WECHAT)).rows[7]

  async def run():
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.grant(write=True)
      args = await _review_book(mcp, {bank.method: "1002", platform.method: "1002"})
      book = args["book"]
      (b,) = await _seed_bill_rows(book, [bank])
      (draft,) = (await _review_generate(mcp, args, await _review_preview(mcp, args)))[
        "drafts"
      ]
      tx = draft["id"]
      await mcp.action(
        f"accounting_patch_draft({{'book':{book},'tx':{tx},'body':{{'memo':'原摘要'}}}})"
      )
      await mcp.action(f"accounting_post({{'book':{book},'tx':{tx}}})")
      (item,) = await _seed_bill_rows(book, [platform])
      wrong = {**args, "matches": {item: b}}
      result = await mcp.query(f"accounting_bill_preview({wrong!r})", error=True)
      assert "键须为银行行" in result["message"]
      fixed = {**args, "matches": {b: item}}
      preview = await _review_preview(mcp, fixed)
      assert "保留摘要" in preview["rows"][0]["reason"]
      assert (await _review_generate(mcp, fixed, preview))["linked"] == [tx]
      saved = await mcp.query(f"accounting_voucher({{'book':{book},'tx':{tx}}})")
      assert saved["memo"] == "原摘要" and set(saved["evidence"]) == {b, item}

  async_runner.run(run())
