"""Personal bill format and reconciliation acceptance using fictional exports."""

from dataclasses import replace
from decimal import Decimal
from io import BytesIO
import re
from pathlib import Path

import pytest
from pyzipper import AESZipFile, WZ_AES

from extensions.accounting.bill_formats import BillError, parse_statement
from extensions.accounting.bill_matching import Item, reconcile
from inkcre_core.business.info_base.files import store_file
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extension_program.harness import ACTION, serve_extension

SAMPLES = Path(__file__).parent / "fixtures" / "bills"
WECHAT = "wechat_sample.xlsx"
ALIPAY = "alipay_sample.csv"
MEITUAN = "meituan_sample.csv"
BANK_A = "ccb_account_a_sample.xls"
BANK_B = "ccb_account_b_sample.xls"


def _fixture(name: str) -> bytes:
  return (SAMPLES / name).read_bytes()


def test_formats_validate_before_reconciling():
  statements = [
    parse_statement(_fixture(name)) for name in (WECHAT, ALIPAY, MEITUAN, BANK_A, BANK_B)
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


def test_same_day_same_amount_requires_balanced_multiplicity():
  platform = parse_statement(_fixture(WECHAT)).rows[7]
  bank = parse_statement(_fixture(BANK_A)).rows[8]
  assert platform.value == bank.value and platform.day == bank.day
  rows = [
    Item(1, platform),
    Item(2, replace(platform, number="fictional-second-order")),
    Item(3, bank),
    Item(4, replace(bank, number="fictional-second-bank", balance="250.00")),
  ]
  groups = reconcile(rows, {}, [])
  assert len(groups) == 2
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

  from inkcre_core.business.info_base.files import FileError, MAX_ZIP_MEMBERS, unzip

  with pytest.raises(FileError, match="required"):
    unzip(_aes_zip(), None)
  with pytest.raises(FileError, match="Incorrect ZIP password"):
    unzip(_aes_zip(), b"fictional-wrong-password")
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
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      await _journey(mcp, caplog)

  async_runner.run(exercise())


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

  async with graph_uow() as graph:
    archive = await store_file(graph, _aes_zip(), "示例加密文件.zip")
    alipay = await store_file(graph, _fixture(ALIPAY), "随意命名.data")
    meituan = await store_file(graph, _fixture(MEITUAN), "随意命名.data")
    bank_b = await store_file(graph, _fixture(BANK_B), "随意命名.data")
    overlap = await store_file(graph, _meituan_overlap(), "相邻美团账单.csv")
    broken = await store_file(
      graph, _fixture(ALIPAY).replace(b"7.50", b"7.51", 1), "false.xlsx"
    )
  script = f'core_extract_zip({{"file": {archive.id}}})'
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
  members = await mcp._call(
    ACTION, {"script": script, "summary": "解压", "password": password}, False
  )
  assert [row["filename"] for row in members] == ["微信明细.xlsx", "建行明细.xls"]
  assert await action(script) == members
  assert password not in caplog.text and incorrect not in caplog.text

  async def prepare_book(name, files):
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

  files = [members[0]["id"], members[1]["id"], alipay.id, meituan.id, bank_b.id]
  book, chart, reports = await prepare_book("虚构账簿", files)
  assert [report["added"] for report in reports] == [11, 15, 10, 8, 5]
  rejected = await action(
    f"accounting_bill_import({{'book': {book}, 'file': {broken.id}}})", error=True
  )
  assert "支出金额不符" in rejected["message"]

  def preview_args(book, chart):
    return {
      "book": book,
      "status": "all",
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
  result = await action('accounting_create_personal_book({"name": "补导对账验收"})')
  book = result["id"]
  chart = {
    row["code"]: row["id"]
    for row in await query(f"accounting_accounts({{'book': {book}}})")
  }
  await action(f"accounting_bill_import({{'book': {book}, 'file': {platform.id}}})")
  methods = {"建设银行储蓄卡(2222)": chart["1003"], "零钱": chart["1004"]}
  await action(f"accounting_bill_map({{'book': {book}, 'methods': {methods!r}}})")
  day = {"book": book, "start": "2031-06-09", "end": "2031-06-09"}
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
