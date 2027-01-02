"""Validate the complete export before any bill rows are written."""

import csv
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from io import StringIO
import re
from struct import error as StructError, unpack_from
from zipfile import BadZipFile

from openpyxl import load_workbook  # pyrefly: ignore[untyped-import]
from openpyxl.utils.exceptions import InvalidFileException  # pyrefly: ignore[untyped-import]
import xlrd  # pyrefly: ignore[untyped-import]
from xlrd import biffh  # pyrefly: ignore[untyped-import]
from xlrd.biffh import XLRDError  # pyrefly: ignore[untyped-import]

from inkcre_core.business.info_base.files import FileError, workbook_zip

from .graph import encoded

CHINA = timezone(timedelta(hours=8))
ZERO = Decimal("0.00")
MAX_ROWS = 5000
WECHAT = (
  "交易时间|交易类型|交易对方|商品|收/支|金额(元)|支付方式|当前状态|交易单号|商户单号|备注"
)
ALIPAY = (
  "交易时间|交易分类|交易对方|对方账号|商品说明|收/支|金额|收/付款方式|"
  "交易状态|交易订单号|商家订单号|备注|"
)
MEITUAN = (
  "交易创建时间|交易成功时间|交易类型|订单标题|收/支|支付方式|"
  "订单金额|实付金额|交易单号|商家单号|备注"
)
CCB = "序号|摘要|币别|钞汇|交易日期|交易金额|账户余额|交易地点/附言|对方账号与户名"
CCB_CORPORATE = [
  "账号",
  "账户名称",
  "交易时间",
  "借方发生额（支取）",
  "贷方发生额（收入）",
  "余额",
  "币种",
  "对方户名",
  "对方账号",
  "对方开户机构",
  "记账日期",
  "摘要",
  "备注",
  "账户明细编号-交易流水号",
  "企业流水号",
  "凭证种类",
  "凭证号",
  *(f"个性化信息名称{n}" for n in range(1, 11)),
  *(f"个性化信息{n}" for n in range(1, 11)),
  "交易介质编号",
]
ALIPAY_TYPES = frozenset(
  "餐饮美食 其他 交通出行 日用百货 商业服务 家居家装 数码电器 服饰装扮 转账红包 "
  "账户存取 退款 文化休闲 生活服务 收入 教育培训 美容美发 保险 酒店旅游 信用借还".split()
)
ALIPAY_DISCOUNTS = frozenset(
  "碰一下立减 碰友日立减 闪购支付红包 优惠 现金抵价券 支付立减优惠 建设银行立减金 "
  "品牌商家立减优惠 国家补贴 红包 农业银行立减金".split()
)
WX_TYPES = frozenset(
  "商户消费 转账 群收款 零钱充值 扫二维码付款 微信红包（单发） 微信红包 "
  "微信红包（群红包） "
  "转入零钱通-来自零钱 零钱通转出-到零钱 零钱提现".split()
)
WX_STATES = frozenset(
  "支付成功 已存入零钱 对方已收钱 已全额退款 充值完成 已转账 对方已退还 "
  "资金已到账 提现已到账".split()
)
ALIPAY_STATES = frozenset(
  "交易成功 退款成功 支付成功 等待确认收货 交易关闭 赔付成功".split()
)
CARD = re.compile(
  r"(中国建设银行|建设银行|建行|中国银行|农业银行)(储蓄卡|信用卡)(?:\(([0-9]{4})\))?"
)
ACCOUNT_ALIASES = {"中国建设银行": "建设银行", "建行": "建设银行"}


@dataclass(frozen=True)
class Bank:
  name: str
  prefix: str

  def method(self, account: str) -> str:
    return f"{self.prefix}({account})"

  def saved_card(self, tail: str) -> str:
    return f"{self.name}储蓄卡({tail})"


BANKS = {"ccb": Bank("建设银行", "建行账户"), "boc": Bank("中国银行", "中行账户")}


def bank_for_method(method: str) -> Bank | None:
  return next(
    (
      bank
      for bank in BANKS.values()
      if method.startswith(bank.prefix + "(") and method.endswith(")")
    ),
    None,
  )


class BillError(ValueError):
  pass


@dataclass(frozen=True)
class BillRow:
  source: str
  number: str
  at: str
  kind: str
  amount: str
  method: str
  direction: str
  name: str
  party: str = ""
  note: str = ""
  status: str = ""
  merchant_number: str = ""
  balance: str = ""
  bank_account: str = ""
  bank_peer: str = ""
  transfer: str = ""
  fee: str = "0.00"
  mixed: bool = False
  corporate_reference: str = ""
  booking_date: str = ""

  @property
  def is_bank(self) -> bool:
    return self.source in BANKS

  @property
  def key(self) -> str:
    return f"{self.source}:{self.number}"

  @property
  def day(self) -> str:
    return self.at[:10]

  @property
  def value(self) -> Decimal:
    return Decimal(self.amount)


@dataclass(frozen=True)
class Statement:
  source: str
  rows: list[BillRow]
  bank_account: str = ""
  start: str = ""
  end: str = ""
  exported_at: str = ""
  format: str = ""
  bank_account_source: str | None = None
  opening_balance: str | None = None
  closing_balance: str | None = None


def _text(value: object) -> str:
  result = "" if value is None else str(value).strip()
  if "\x00" in result or len(result) > 2048:
    raise BillError("字段过长或包含 NUL")
  return result


def _optional(value: str) -> str:
  return "" if value == "/" else value


def _money(value: str) -> Decimal:
  cleaned = value.removeprefix("¥").removeprefix("￥")
  if not re.fullmatch(
    r"[+-]?(?:[0-9]{1,16}|[0-9]{1,3}(?:,[0-9]{3}){1,5})(?:\.[0-9]{1,2})?", cleaned
  ):
    raise BillError(f"金额格式不受支持：{value!r}")
  return Decimal(cleaned.replace(",", "")).quantize(ZERO)


def _time(value: str, *, bank: bool = False) -> str:
  parsed = datetime.strptime(value, "%Y%m%d" if bank else "%Y-%m-%d %H:%M:%S")
  return parsed.replace(tzinfo=CHINA).isoformat()


def _known(field: str, value: str, allowed) -> None:
  if value not in allowed:
    raise BillError(f"未知{field}：{value!r}")


def _match(pattern: str, value: str) -> tuple[str, ...]:
  match = re.search(pattern, value)
  if not match:
    raise BillError(f"缺少或无法识别校验字段：{pattern}")
  return match.groups()


def _method(value: str, allowed: set[str]) -> str:
  card = CARD.fullmatch(value)
  if card:
    bank, kind, tail = card.groups()
    return ACCOUNT_ALIASES.get(bank, bank) + kind + (f"({tail})" if tail else "")
  _known("支付方式", value, allowed)
  return value


def _expect(field: str, declared: int | Decimal, calculated: int | Decimal) -> None:
  if declared != calculated:
    raise BillError(f"{field}不符：账单写明 {declared}，根据明细得到 {calculated}")


def _total_rows(header: str, count: int) -> None:
  (declared,) = _match(r"共\s*[:：]?\s*([0-9]+)\s*笔记录", header)
  _expect("总笔数", int(declared), count)


def _summary(
  header: str, label: str, count: int, *amounts: Decimal, optional: bool = False
) -> None:
  if optional and label not in header and count == 0:
    return
  declared_count, declared_amount = _match(
    rf"{label}\s*[:：]\s*([0-9]+)\s*笔\s*([¥￥0-9,.+-]+)\s*元", header
  )
  _expect(f"{label}笔数", int(declared_count), count)
  reported = _money(declared_amount)
  if reported not in amounts:
    expected = " 或 ".join(map(str, amounts))
    raise BillError(f"{label}金额不符：账单写明 {reported}，根据明细得到 {expected}")


def _table(
  rows: Iterable[Iterable[object]], header: str
) -> tuple[str, list[tuple[int, list[str]]]]:
  names = header.split("|")
  preface = []
  data = []
  found = False
  for number, raw in enumerate(rows, 1):
    if number > MAX_ROWS + 128:
      raise BillError("账单表格超出支持的行数")
    row = [_text(cell) for cell in raw]
    if not any(row):
      continue
    if not found:
      if row == names or (not names[-1] and row == names[:-1]):
        found = True
      else:
        preface.append(" ".join(filter(None, row)))
        if len(preface) > 128:
          break
      continue
    if not names[-1] and len(row) == len(names) - 1:
      row.append("")
    if len(row) != len(names) or (not names[-1] and row[-1]):
      raise BillError(f"第 {number} 行列数或空白列不符")
    data.append((number, row))
    if len(data) > MAX_ROWS:
      raise BillError(f"账单超过 {MAX_ROWS} 行")
  if not found:
    raise BillError("找不到支持的账单表头")
  return "\n".join(preface), data


def _wechat(row: list[str]) -> BillRow:
  at, kind, party, name, direction, amount, method, status, number, merchant, note = row
  bank_transfer = re.fullmatch(
    r"(?:转入零钱通-来自|零钱通转出-到)(建设银行|中国银行|CCB|BOC)\(([0-9]{4})\)",
    kind,
  )
  if not (kind.endswith("-退款") or bank_transfer):
    _known("微信交易类型", kind, WX_TYPES)
  if not re.fullmatch(r"已退款(?:¥[0-9.]+|\(¥[0-9.]+\))", status):
    _known("微信状态", status, WX_STATES)
  _known("收支方向", direction, {"/", "收入", "支出"})
  method = _method(method, {"零钱", "零钱通", "/"})
  transfer = ""
  if kind in {"零钱充值", "零钱提现"}:
    transfer = "零钱"
  elif kind == "转入零钱通-来自零钱":
    method, transfer = "零钱", "零钱通"
  elif kind == "零钱通转出-到零钱":
    method, transfer = "零钱通", "零钱"
  elif bank_transfer:
    bank, tail = bank_transfer.groups()
    bank = {"CCB": "建设银行", "BOC": "中国银行"}.get(bank, bank)
    card = f"{bank}储蓄卡({tail})"
    if CARD.fullmatch(method) and method != card:
      raise BillError("微信零钱通的交易类型与支付方式指向不同银行卡")
    method, transfer = card, "零钱通"
  if method == "/" and direction == "收入":
    method = "零钱"
  fee = _money(note.removeprefix("服务费")) if note.startswith("服务费") else ZERO
  value = _money(amount)
  if fee < 0 or fee >= value and fee:
    raise BillError("手续费必须小于交易金额")
  return BillRow(
    "wechat",
    number,
    _time(at),
    kind,
    str(value),
    method,
    direction,
    _optional(name) or party or kind,
    party,
    _optional(note),
    status,
    _optional(merchant),
    transfer=transfer,
    fee=str(fee),
  )


def _alipay(row: list[str]) -> BillRow:
  at, kind, party, _, name, direction, amount, method, status, number, merchant, note, _ = (
    row
  )
  _known("支付宝交易分类", kind, ALIPAY_TYPES)
  _known("支付宝状态", status, ALIPAY_STATES)
  _known("收支方向", direction, {"不计收支", "收入", "支出"})
  main, *components = method.split("&")
  for component in components:
    _known("支付宝附加支付方式", component, ALIPAY_DISCOUNTS | {"账户余额"})
  value = _money(amount)
  # 全额抵扣时首项也是优惠。保留原行，不将优惠当成资金账户。
  if value == ZERO and main in ALIPAY_DISCOUNTS:
    main = ""
  method = _method(main, {"", "账户余额", "账户余额(个人余额)"})
  if method.startswith("账户余额"):
    method = "支付宝余额"
  transfer = ""
  if kind == "账户存取" and status in {"交易成功", "支付成功"}:
    if name.startswith("充值") and direction == "不计收支":
      method, transfer = ("" if method == "支付宝余额" else method), "支付宝余额"
    elif "小荷包" in name and ("转入" in name or "转出" in name):
      transfer = "支付宝小荷包"
  return BillRow(
    "alipay",
    number,
    _time(at),
    kind,
    str(value),
    method,
    direction,
    name or party or kind,
    party,
    _optional(note),
    status,
    _optional(merchant),
    transfer=transfer,
    mixed="账户余额" in components,
  )


def _meituan(row: list[str]) -> BillRow:
  created, at, kind, name, direction, method, listed, amount, number, merchant, note = row
  _known("美团交易类型", kind, {"支付", "退款", "还款"})
  _known("收支方向", direction, {"收入"} if kind == "退款" else {"支出"})
  _time(created)
  _money(listed)
  return BillRow(
    "meituan",
    f"{number}:{kind}" if number else "",
    _time(at),
    kind,
    str(_money(amount)),
    _method(method, {"微信支付", "支付宝支付", "美团月付"}),
    direction,
    name or kind,
    note=_optional(note),
    merchant_number=_optional(merchant),
    transfer="美团月付" if kind == "还款" else "",
  )


def _platform(source: str, preface: str, rows: list[tuple[int, list[str]]]) -> Statement:
  parse = {"wechat": _wechat, "alipay": _alipay, "meituan": _meituan}[source]
  parsed = []
  seen = set()
  groups: dict[str, list[BillRow]] = {"收入": [], "支出": [], "/": [], "不计收支": []}
  for line, fields in rows:
    try:
      row = parse(fields)
      if not row.number or row.number == "/" or row.number in seen:
        raise BillError("缺少交易编号或编号重复")
      if row.value < 0:
        raise BillError("平台金额不能为负数")
      seen.add(row.number)
      parsed.append(row)
      groups[row.direction].append(row)
    except ValueError as error:
      raise BillError(f"第 {line} 行：{error}") from None
  _total_rows(preface, len(parsed))
  spent = sum((row.value for row in groups["支出"]), ZERO)
  if source == "alipay":
    originals = {row.number: row for row in groups["支出"]}
    spent -= sum(
      (row.value for row in originals.values() if row.status == "交易关闭"), ZERO
    )
    for row in groups["不计收支"]:
      if row.status in {"退款成功", "赔付成功"}:
        original = originals.get(re.split(r"[_*]", row.number, maxsplit=1)[0])
        if original and original.status != "交易关闭":
          spent -= row.value
  expenses = (spent,)
  if source == "meituan":
    without_repayment = spent - sum(
      (row.value for row in groups["支出"] if row.kind == "还款"), ZERO
    )
    if without_repayment != spent:
      expenses += (without_repayment,)
  _summary(preface, "支出", len(groups["支出"]), *expenses)
  neutral = "/" if source == "wechat" else "不计收支"
  for label, key in (
    ("收入", "收入"),
    ("中性交易" if neutral == "/" else neutral, neutral),
  ):
    group = groups[key]
    _summary(
      preface,
      label,
      len(group),
      sum((row.value for row in group), ZERO),
      optional=source == "meituan" and key == neutral,
    )

  exported = re.search(r"导出时间[:：]\s*\[?(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", preface)

  def period_date(label: str, fallback: str) -> str:
    # 部分平台的导出区间只有日期，交易首末日不能替代声明的区间。
    match = re.search(label + r"[:：]\s*\[?(\d{4}-\d{2}-\d{2})(?!\d)", preface)
    return datetime.strptime(match[1], "%Y-%m-%d").date().isoformat() if match else fallback

  days = [row.day for row in parsed]
  return Statement(
    source,
    parsed,
    start=period_date("起始时间", min(days, default="")),
    end=period_date("终止时间", max(days, default="")),
    exported_at=_time(exported[1]) if exported else "",
    format={"wechat": "wechat_xlsx", "alipay": "alipay_csv", "meituan": "meituan_csv"}[
      source
    ],
  )


def _ccb(preface: str, rows: list[tuple[int, list[str]]]) -> Statement:
  if "中国建设银行个人活期账户全部交易明细" not in preface:
    raise BillError("只支持建设银行个人活期账户全部交易明细")
  (account,) = _match(r"卡号/账号[:：]\s*([0-9]+)", preface)
  (start,) = _match(r"起始日期[:：]\s*([0-9]{8})", preface)
  (end,) = _match(r"结束日期[:：]\s*([0-9]{8})", preface)
  start, end = _time(start, bank=True)[:10], _time(end, bank=True)[:10]
  if end < start:
    raise BillError("银行账单起止日期颠倒")
  expenses, income = _match(r"总支出[:：]\s*([0-9,.]+)\s+总收入[:：]\s*([0-9,.]+)", preface)
  parsed = []
  previous_balance = None
  previous_date = start
  for index, (line, fields) in enumerate(rows, 1):
    try:
      sequence, kind, currency, tender, when, amount, balance, note, counterparty = fields
      _expect("流水序号", int(sequence), index)
      if not kind:
        raise BillError("建行摘要为空")
      _known("币别", currency, {"人民币元"})
      _known("钞汇", tender, {"钞"})
      at = _time(when, bank=True)
      if not previous_date <= at[:10] <= end:
        raise BillError("银行交易日期乱序或超出导出范围")
      value, after = _money(amount), _money(balance)
      if previous_balance is not None:
        _expect("余额链", after, previous_balance + value)
      previous_balance, previous_date = after, at[:10]
      number = hashlib.sha256(
        encoded(
          {
            "account": account,
            "date": at,
            "amount": str(value),
            "balance": str(after),
            "kind": kind,
            "note": note,
            "counterparty": counterparty,
          }
        ).encode()
      ).hexdigest()
      peer, _, party = counterparty.partition("/")
      parsed.append(
        BillRow(
          "ccb",
          number,
          at,
          kind,
          str(abs(value)),
          BANKS["ccb"].method(account),
          "支出" if value < 0 else "收入",
          party or kind,
          party,
          note,
          balance=str(after),
          bank_account=account,
          bank_peer=peer,
        )
      )
    except ValueError as error:
      raise BillError(f"第 {line} 行：{error}") from None
  _expect(
    "支出金额",
    _money(expenses),
    sum((r.value for r in parsed if r.direction == "支出"), ZERO),
  )
  _expect(
    "收入金额",
    _money(income),
    sum((r.value for r in parsed if r.direction == "收入"), ZERO),
  )
  if len({r.key for r in parsed}) != len(parsed):
    raise BillError("建行文件内出现无法区分的流水")
  first = parsed[0] if parsed else None
  opening = (
    Decimal(first.balance) + (first.value if first.direction == "支出" else -first.value)
    if first
    else None
  )
  return Statement(
    "ccb",
    parsed,
    account,
    start,
    end,
    format="ccb_personal_xls",
    bank_account_source="file",
    opening_balance=str(opening) if opening is not None else None,
    closing_balance=str(previous_balance) if previous_balance is not None else None,
  )


def _corporate_footer(fields: list[str]) -> tuple[str, str, Decimal, int, Decimal, int]:
  if len(fields) != 5:
    raise BillError("建行对公账单尾行应包含查询期间、借贷金额及笔数")
  period, debit, debit_count, credit, credit_count = fields
  start, end = _match(r"^本次查询时间[:：]\s*(\d{8})-(\d{8})$", period)
  start, end = _time(start, bank=True)[:10], _time(end, bank=True)[:10]
  if end < start:
    raise BillError("银行账单起止日期颠倒")
  (debit_amount,) = _match(r"^借方发生额[:：]\s*([0-9,.]+)$", debit)
  (credit_amount,) = _match(r"^贷方发生额[:：]\s*([0-9,.]+)$", credit)
  (debits,) = _match(r"^借方交易笔数[:：]\s*([0-9]+)$", debit_count)
  (credits,) = _match(r"^贷方交易笔数[:：]\s*([0-9]+)$", credit_count)
  return start, end, _money(debit_amount), int(debits), _money(credit_amount), int(credits)


def _corporate_row(fields: list[str]) -> tuple[BillRow, str]:
  if len(fields) != len(CCB_CORPORATE):
    raise BillError("建行对公账单明细列数不符")
  (
    account,
    account_name,
    when,
    debit,
    credit,
    balance,
    currency,
    party,
    peer,
    _,
    booked,
    kind,
    note,
    reference,
  ) = fields[:14]
  if not account.isdigit() or not account_name:
    raise BillError("建行对公账单缺少账号或账户名称")
  _known("币种", currency, {"人民币元"})
  debit_value, credit_value = _money(debit), _money(credit)
  if min(debit_value, credit_value) < ZERO or (debit_value > ZERO) == (credit_value > ZERO):
    raise BillError("借贷金额必须恰有一方为正数")
  if not re.fullmatch(r"[0-9]+-[A-Za-z0-9]+", reference):
    raise BillError("账户明细编号-交易流水号格式不受支持")
  at = datetime.strptime(when, "%Y%m%d %H:%M:%S").replace(tzinfo=CHINA).isoformat()
  booking_date = _time(booked, bank=True)[:10]
  number = hashlib.sha256(
    encoded({"account": account, "reference": reference}).encode()
  ).hexdigest()
  return BillRow(
    "ccb",
    number,
    at,
    kind,
    str(debit_value + credit_value),
    BANKS["ccb"].method(account),
    "支出" if debit_value else "收入",
    party or kind,
    party,
    note,
    balance=str(_money(balance)),
    bank_account=account,
    bank_peer=peer,
    corporate_reference=reference,
    booking_date=booking_date,
  ), account_name


def _ccb_corporate(rows: Iterable[Iterable[object]]) -> Statement:
  parsed: list[BillRow] = []
  header = False
  footer = None
  account_name = ""
  opening = previous_balance = None
  for line, raw in enumerate(rows, 1):
    fields = [_text(cell) for cell in raw]
    if not any(fields):
      continue
    if not header:
      if fields != CCB_CORPORATE:
        raise BillError("建行对公账单表头不符")
      header = True
      continue
    if footer is not None:
      raise BillError("建行对公账单尾行后仍有数据")
    if fields[0].startswith("本次查询时间"):
      footer = _corporate_footer(fields)
      continue
    try:
      row, name = _corporate_row(fields)
      value = row.value if row.direction == "收入" else -row.value
      after = Decimal(row.balance)
      if parsed:
        if row.bank_account != parsed[0].bank_account or name != account_name:
          raise BillError("建行对公账单存在多个账户")
        if row.booking_date < parsed[-1].booking_date:
          raise BillError("银行记账日期乱序")
        assert previous_balance is not None
        _expect("余额链", after, previous_balance + value)
      else:
        account_name = name
        opening = after - value
      previous_balance = after
      parsed.append(row)
    except ValueError as error:
      message = str(error) if isinstance(error, BillError) else "日期或字段格式不受支持"
      raise BillError(f"第 {line} 行：{message}") from None
  if not header or footer is None:
    raise BillError("建行对公账单缺少表头或查询汇总尾行")
  start, end, debit, debits, credit, credits = footer
  if any(not start <= row.booking_date <= end for row in parsed):
    raise BillError("银行记账日期超出查询范围")
  expenses = [row.value for row in parsed if row.direction == "支出"]
  income = [row.value for row in parsed if row.direction == "收入"]
  _expect("借方交易笔数", debits, len(expenses))
  _expect("贷方交易笔数", credits, len(income))
  _expect("借方发生额", debit, sum(expenses, ZERO))
  _expect("贷方发生额", credit, sum(income, ZERO))
  if len({row.key for row in parsed}) != len(parsed):
    raise BillError("建行对公账单内出现重复流水编号")
  return Statement(
    "ccb",
    parsed,
    parsed[0].bank_account if parsed else "",
    start,
    end,
    format="ccb_corporate_txt",
    bank_account_source="file" if parsed else None,
    opening_balance=str(opening) if opening is not None else None,
    closing_balance=str(previous_balance) if previous_balance is not None else None,
  )


def _corporate_records(text: str) -> Iterable[list[str]]:
  lines = list(StringIO(text, newline=""))
  reader = csv.reader(lines, strict=True)
  while True:
    first = reader.line_num
    try:
      yield next(reader)
    except StopIteration:
      return
    except csv.Error:
      # CCB corporate exports sometimes write literal quotation marks in the remark
      # field. Recover only one fully quoted 38-column record with an invalid remark.
      if reader.line_num != first + 1:
        raise
      line = lines[first].rstrip("\r\n")
      if not line.startswith('"') or not line.endswith('"'):
        raise
      cells = line[1:-1].split('","')
      if len(cells) != len(CCB_CORPORATE):
        raise
      row = []
      for index, cell in enumerate(cells):
        if index == 12:
          row.append(cell.replace('""', '"'))
        else:
          parsed = next(csv.reader([f'"{cell}"'], strict=True))
          if len(parsed) != 1:
            raise BillError("建行对公账单引号错误")
          row.append(parsed[0])
      yield row


def _csv(raw: bytes) -> Statement:
  for codec in ("utf-8-sig", "gb18030"):
    try:
      text = raw.decode(codec)
    except UnicodeDecodeError:
      continue
    first = {
      line.lstrip().partition(",")[0].strip('"') for line in text.split("\n", 129)[:129]
    }
    if CCB_CORPORATE[0] in first:
      return _ccb_corporate(_corporate_records(text))
    for source, header in (("alipay", ALIPAY), ("meituan", MEITUAN)):
      if header.partition("|")[0] in first:
        return _platform(
          source, *_table(csv.reader(StringIO(text, newline=""), strict=True), header)
        )
  raise BillError(
    "无法识别账单，支持微信 XLSX、支付宝或美团 CSV、建行个人活期明细 XLS、建行对公明细 TXT"
  )


def _read_wechat(package) -> Statement:
  workbook = load_workbook(package, read_only=True, data_only=True, keep_links=False)
  try:
    if len(workbook.worksheets) != 1:
      raise BillError("微信账单应只有一个工作表")
    sheet = workbook.worksheets[0]
    sheet.reset_dimensions()
    return _platform(
      "wechat", *_table(sheet.iter_rows(max_col=11, values_only=True), WECHAT)
    )
  finally:
    workbook.close()


def _read_ccb(raw: bytes) -> Statement:
  book = xlrd.open_workbook(
    file_contents=raw, logfile=StringIO(), on_demand=True, ragged_rows=True
  )
  try:
    if book.nsheets != 1:
      raise BillError("建行账单应只有一个工作表")
    # xlrd 2.x reads worksheet records through this per-book method.
    # Reject wide and distant cells before xlrd grows its sparse row lists.
    get_record = book.get_record_parts
    cells = 0

    def bounded_record():
      nonlocal cells
      opcode, size, data = get_record()
      if biffh.is_cell_opcode(opcode):
        row, first = unpack_from("<HH", data)
        last = unpack_from("<H", data, size - 2)[0] if opcode == biffh.XL_MULRK else first
        cells += max(1, last - first + 1)
        if row >= MAX_ROWS + 128 or not first <= last < 9 or cells > (MAX_ROWS + 128) * 9:
          raise BillError("建行账单超过支持的工作表行列范围")
      return opcode, size, data

    book.get_record_parts = bounded_record
    sheet = book.sheet_by_index(0)
    if sheet.nrows > MAX_ROWS + 128 or sheet.ncols > 9:
      raise BillError("建行账单超过支持的工作表行列范围")

    def padded_rows():
      for index in range(sheet.nrows):
        values = sheet.row_values(index)
        yield [*values, *([None] * (9 - len(values)))]

    return _ccb(*_table(padded_rows(), CCB))
  finally:
    book.release_resources()


def parse_statement(raw: bytes) -> Statement:
  try:
    if raw.startswith(b"PK\x03\x04"):
      with workbook_zip(raw) as package:
        return _read_wechat(package)

    if raw.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
      return _read_ccb(raw)
    return _csv(raw)
  except (BillError, FileError) as error:
    raise BillError(str(error)) from None
  except (
    BadZipFile,
    InvalidFileException,
    XLRDError,
    csv.Error,
    ValueError,
    KeyError,
    IndexError,
    OverflowError,
    StructError,
  ):
    raise BillError("账单文件损坏或格式不受支持") from None
