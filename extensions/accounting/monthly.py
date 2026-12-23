"""Rebuildable whole-month summaries derived from posted vouchers."""

from calendar import monthrange
from collections import defaultdict
from datetime import date
from fractions import Fraction

from .domain import exact, signed
from .graph import Data, Graph, view

SUMMARY = "monthly_summary_v1"
AMOUNTS = (
  "debit",
  "credit",
  "quantity_debit",
  "quantity_credit",
  "income_debit",
  "income_credit",
)


def is_transfer(doc: Data) -> bool:
  return "profit_transfer" in (doc.get("kind"), doc.get("original_kind"))


def cash_legs(lines: list[Data], cash_ids: set[int], *, transfer: bool):
  cash = [(line, signed(line)) for line in lines if line["account_id"] in cash_ids]
  net = sum((value for _, value in cash), Fraction())
  if not net:
    return
  counterparts = [
    (line, -signed(line)) for line in lines if line["account_id"] not in cash_ids
  ]
  # In a mixed-direction voucher there is no unambiguous counterpart allocation.
  ambiguous = transfer or any(value * net < 0 for _, value in cash + counterparts)
  for line, value in cash if ambiguous else counterparts:
    if value:
      yield line, value, not ambiguous


class Monthly:
  def __init__(self, saved: Data):
    self.accounts = defaultdict(
      lambda: dict.fromkeys(AMOUNTS, Fraction()),
      {
        int(identity): {field: Fraction(value) for field, value in totals.items()}
        for identity, totals in saved.get("accounts", {}).items()
      },
    )
    self.flows = {
      (identity, code): (Fraction(value), count)
      for identity, code, value, count in saved.get("flows", [])
    }

  def add(self, doc: Data, lines: list[Data], cash_ids: set[int]) -> None:
    transfer = is_transfer(doc)
    for line in lines:
      totals = self.accounts[line["account_id"]]
      side = line["side"]
      base = Fraction(line["base_value"])
      totals[side] += base
      totals["quantity_" + side] += Fraction(line["quantity"])
      if not transfer:
        totals["income_" + side] += base
    for line, value, classified in cash_legs(lines, cash_ids, transfer=transfer):
      key = (line["account_id"], line.get("cash_flow")) if classified else (None, None)
      amount, count = self.flows.get(key, (Fraction(), 0))
      self.flows[key] = (amount + value, count + 1)

  def dump(self) -> Data:
    return {
      "accounts": {
        str(identity): {field: exact(value) for field, value in totals.items()}
        for identity, totals in self.accounts.items()
      },
      "flows": [
        [identity, code, exact(value), count]
        for (identity, code), (value, count) in self.flows.items()
      ],
    }


async def period_documents(graph: Graph, book: int) -> dict[str, Data]:
  return {row["key"]: row for row in map(view, await graph.children(book, "period"))}


def closed_through(periods: dict[str, Data]) -> str:
  return max((key for key, period in periods.items() if period["closed"]), default="")


async def available(graph: Graph, book: int, start: str | None, end: str | None):
  if start is not None and date.fromisoformat(start).day != 1:
    return None
  if end is not None:
    final = date.fromisoformat(end)
    if final.day != monthrange(final.year, final.month)[1]:
      return None
  periods = [
    period
    for period in (await period_documents(graph, book)).values()
    if end is None or period["start"] <= end
  ]
  if any(SUMMARY not in period for period in periods):
    return None
  return periods
