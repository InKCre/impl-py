"""Fictional bank and payment exports used by both interfaces."""

from functools import cache
from pathlib import Path

from extensions.accounting.bill_formats import BillRow, parse_statement

BILLS = Path(__file__).parent / "fixtures" / "bills"
WECHAT = BILLS / "wechat_sample.xlsx"
ALIPAY = BILLS / "alipay_sample.csv"
MEITUAN = BILLS / "meituan_sample.csv"
BANK_A = BILLS / "ccb_account_a_sample.xls"
BANK_B = BILLS / "ccb_account_b_sample.xls"


@cache
def rows(source: Path) -> tuple[BillRow, ...]:
  return tuple(parse_statement(source.read_bytes()).rows)


def row(source: Path, kind: str, amount: str) -> BillRow:
  """Identify a trade independently of export order."""
  (match,) = [r for r in rows(source) if (r.kind, r.amount) == (kind, amount)]
  return match
