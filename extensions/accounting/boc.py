"""Bank of China personal debit statements. Validate every page before import."""

from datetime import date
from decimal import Decimal
from hashlib import sha256
import re

from .bill_formats import (
  BANKS,
  MAX_ROWS,
  ZERO,
  BillError,
  BillRow,
  Statement,
  _expect,
  _money,
  _text,
  _time,
)

_COLUMNS = (
  "记账日期 记账时间 币别 金额 余额 交易名称 渠道 网点名称 "
  "附言 对方账户名 对方卡号/账号 对方开户行"
)
_HEADER = re.compile(
  r"中国银行交易流水明细清单\s+交易区间：\s*(?P<start>[0-9-]+)\s*至\s*(?P<end>[0-9-]+)"
  r"\s+客户姓名：\s*(?P<owner>.+?)\s+页数:\s*(?P<page>\d+)\s*/\s*(?P<pages>\d+)"
  r"\s+借记卡号：\s*(?P<card>[0-9]{12,24})\s+借方发生数：\s*(?P<debit>[0-9.,]+)"
  r"\s+贷方发生数：\s*(?P<credit>[0-9.,]+)\s+行数:\s*(?P<count>\d+)"
  r"\s+账号：\s*(?P<account>[0-9]{6,32})\s+按收支筛选：\s*全部\s+按币种筛选：\s*全部"
  r"\s+打印时间：\s*(?P<printed>[0-9/]+ [0-9:]+)\s+" + re.escape(_COLUMNS)
)
_FOOTER = re.compile(r"温馨提示:[^\n]*\s+第\s*(\d+)\s*页/共\s*(\d+)\s*页\s+-+END-+\s*$")
_RECORD = re.compile(
  r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) 人民币 (\S+) (\S+) (\S+) \S+ \S+ (.+)"
)


def _row(card: str, record: str) -> BillRow:
  match = _RECORD.fullmatch(" ".join(record.split()))
  if not match:
    raise BillError("中行交易列或币种无法识别")
  moment, amount, balance, kind, detail = match.groups()
  at = _time(moment)
  value, after = _money(amount), _money(balance)
  # Printed cells can wrap independently. Keep the complete narrative rather
  # than assigning fragments of an organisation name to the wrong column.
  note = _text(detail)
  if not note.strip(" -"):
    note = ""
  identity = "|".join((card, at, str(value), str(after), kind))
  return BillRow(
    "boc",
    sha256(identity.encode()).hexdigest(),
    at,
    kind,
    str(abs(value)),
    BANKS["boc"].method(card),
    "支出" if value < 0 else "收入",
    note or kind,
    note=note,
    balance=str(after),
    bank_account=card,
  )


def parse_boc(pages: tuple[str, ...]) -> Statement:
  if not pages or not pages[0].lstrip().startswith("中国银行交易流水明细清单"):
    raise BillError("仅支持带文字层的中国银行交易流水明细清单 PDF")
  rows: list[BillRow] = []
  identity = None
  card = start = end = exported = ""
  for index, page in enumerate(pages, 1):
    try:
      text = page.strip()
      head = _HEADER.match(text)
      foot = _FOOTER.search(text)
      if not head or not foot or head.end() >= foot.start():
        raise BillError("中行表头、筛选条件或页尾不完整，请导出全部收支和全部币种")
      if (int(head["page"]), int(head["pages"])) != (
        index,
        len(pages),
      ) or foot.groups() != (head["page"], head["pages"]):
        raise BillError("中行页码或总页数不符")
      current = tuple(
        head[k] for k in ("card", "account", "owner", "start", "end", "printed")
      )
      if identity is not None and identity != current:
        raise BillError("中行账单各页账户、区间或打印时间不一致")
      identity = current
      card = head["card"]
      start, end = (date.fromisoformat(head[k]).isoformat() for k in ("start", "end"))
      exported = _time(head["printed"].replace("/", "-"))
      if start > end:
        raise BillError("中行交易区间颠倒")
      body = text[head.end() : foot.start()].strip()
      records = re.split(r"\n(?=\d{4}-\d{2}-\d{2}\s)", body) if body else []
      _expect("行数", int(head["count"]), len(records))
      if len(rows) + len(records) > MAX_ROWS:
        raise BillError("中行账单明细过多")
      totals = {"支出": ZERO, "收入": ZERO}
      for record in records:
        row = _row(card, record)
        if not start <= row.day <= end or (rows and row.at > rows[-1].at):
          raise BillError("交易时间乱序或超出查询区间")
        if rows and Decimal(row.balance) != _before(rows[-1]):
          raise BillError("中行余额不连续")
        rows.append(row)
        totals[row.direction] += row.value
      _expect("借方发生数", _money(head["debit"]), totals["支出"])
      _expect("贷方发生数", _money(head["credit"]), totals["收入"])
    except ValueError as error:
      reason = str(error) if isinstance(error, BillError) else "日期或字段格式异常"
      raise BillError(f"第 {index} 页：{reason}") from None
  if len({row.key for row in rows}) != len(rows):
    raise BillError("中行账单内出现重复交易")
  return Statement(
    "boc",
    list(reversed(rows)),
    card,
    start,
    end,
    exported,
    format="boc_personal_pdf",
    bank_account_source="file",
    opening_balance=str(_before(rows[-1])) if rows else None,
    closing_balance=rows[0].balance if rows else None,
  )


def _before(row: BillRow) -> Decimal:
  return Decimal(row.balance) + (row.value if row.direction == "支出" else -row.value)
