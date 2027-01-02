"""Fictional Bank of China debit export."""

from dataclasses import replace
from io import BytesIO
import pytest
from pypdf import PdfWriter

from extensions.accounting.bill_formats import BillError
from extensions.accounting.bill_matching import BankPeriod, Item, reconcile
from extensions.accounting.boc import parse_boc
from inkcre_core.business.info_base.files import store_file
from inkcre_core.persistence.info_base.uow import graph_uow
from tests.extension_program.harness import ACTION, serve_extension

from tests.extensions.accounting.test_bills import _review_book

CARD = "6000000000000088"


def page(n):
  row = (
    "02 14:30:01 人民币 -8.00 42.00 网上快捷支付 银企对接 --- 财付通-测试店"
    if n == 1
    else "01 12:30:12 人民币 40.00 50.00 转账收入 银企对接 --- 报销\n测试大学"
  )
  debit, credit = ("8.00", "0.00") if n == 1 else ("0.00", "40.00")
  return f"""中国银行交易流水明细清单
交易区间： 2026-12-01 至2026-12-31 客户姓名： 测试 页数: {n} /2
借记卡号： {CARD} 借方发生数： {debit} 贷方发生数： {credit} 行数: 1
账号： 11111111 按收支筛选： 全部 按币种筛选： 全部 打印时间： 2027/01/02 09:00:00
记账日期 记账时间 币别 金额 余额 交易名称 渠道 网点名称 附言 \
对方账户名 对方卡号/账号 对方开户行
2026-12-{row}
温馨提示: ...
第 {n} 页/共 2 页
--------------------END--------------------"""


def test_chronology_identity_and_bank_qualified_matching():
  statement = parse_boc((page(1), page(2)))
  assert (statement.opening_balance, statement.closing_balance) == ("10.00", "42.00")
  assert statement.bank_account == CARD and "测试大学" in statement.rows[0].note
  bank = statement.rows[1]
  platform = replace(
    bank, source="wechat", method="中国银行储蓄卡(0088)", kind="商户消费", bank_account=""
  )
  coverage = [BankPeriod("boc", CARD, statement.start, statement.end)]
  assert len(reconcile([Item(1, bank), Item(2, platform)], {}, coverage)) == 1
  for method in ("建设银行储蓄卡(0088)", "中国银行储蓄卡(0089)"):
    other = replace(platform, method=method)
    groups = reconcile([Item(1, bank), Item(2, other)], {}, coverage)
    assert len(groups) == 2 and all(not g.pending for g in groups)
  assert reconcile([Item(2, platform)], {}, coverage)[0].pending


@pytest.mark.parametrize(
  "old,new",
  [
    (CARD, "6000000000000089"),
    ("贷方发生数： 40.00", "贷方发生数： 41.00"),
    ("行数: 1", "行数: 2"),
    ("50.00", "51.00"),
    ("人民币", "美元"),
    ("全部", "收入"),
    ("第 2 页", "第 1 页"),
    ("12-01 12:", "12-31 12:"),
  ],
)
def test_rejects_incomplete_or_inconsistent_export(old, new):
  with pytest.raises(BillError):
    parse_boc((page(1), page(2).replace(old, new)))


@pytest.mark.database
def test_mcp_pdf_only_lives_for_one_action(async_runner, monkeypatch):
  from pypdf._page import PageObject

  pages = iter((page(1), page(2)))
  monkeypatch.setattr(PageObject, "extract_text", lambda self: next(pages))
  writer = PdfWriter()
  for _ in range(2):
    writer.add_blank_page(100, 100)
  buf = BytesIO()
  writer.encrypt("fixture")
  writer.write(buf)

  async def scenario():
    async with graph_uow() as uow:
      block = await store_file(uow, buf.getvalue(), "sample.pdf")
    async with serve_extension(monkeypatch, "inkcre/accounting") as mcp:
      mcp.sink.update_config(
        {
          "pat": mcp.sink.config.pat,
          "extensions": {
            "inkcre/core": {"write": True},
            "inkcre/accounting": {"write": True},
          },
        }
      )
      book = (await _review_book(mcp, {f"中行账户({CARD})": "1002"}))["book"]
      request = {"book": book, "file": block.id}
      inspect = f"accounting_bill_inspect({request!r})"
      load = f"accounting_bill_import({request!r})"
      script = f"core_open_pdf({{'file':{block.id}}})\n[{inspect},{load}]"
      args = {"script": script, "summary": "检查并导入测试账单", "password": "wrong"}
      error = await mcp._call(ACTION, args, True)
      assert "Incorrect PDF password" in error["message"]
      checked, receipt = await mcp._call(ACTION, {**args, "password": "fixture"}, False)
      assert checked["source"] == "boc" and checked["closing_balance"] == "42.00"
      assert receipt["added"] == 2 and receipt["format"] == "boc_personal_pdf"
      assert (await mcp.action(load))["duplicates"] == 2
      assert "required" in (await mcp.query(inspect, error=True))["message"]

  async_runner.run(scenario())
