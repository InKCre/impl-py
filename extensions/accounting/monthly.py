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
  unspecified = []
  explicit_net = Fraction()
  for line, value in cash:
    if not value:
      continue
    if code := line.get("cash_flow"):
      explicit_net += value
      yield line, value, None, code
    else:
      unspecified.append((line, value))
  net = sum((value for _, value in unspecified), Fraction())
  if not net:
    return
  counterparts = [
    (line, -value)
    for line in lines
    if line["account_id"] not in cash_ids and (value := signed(line))
  ]
  mixed = any(value * net < 0 for _, value in unspecified + counterparts)
  if explicit_net and not transfer and not mixed and len(counterparts) == 1:
    line, value = counterparts[0]
    if abs(net) <= abs(value):
      yield line, net, line["account_id"], line.get("cash_flow")
      return
  # In a mixed-direction voucher there is no unambiguous counterpart allocation.
  ambiguous = transfer or explicit_net or mixed
  for line, value in unspecified if ambiguous else counterparts:
    if value:
      yield (
        line,
        value,
        None if ambiguous else line["account_id"],
        (None if ambiguous else line.get("cash_flow")),
      )


def flows_current(saved: Data, cash_ids: set[int]) -> bool:
  snapshot = saved.get("cash_accounts")
  return not saved or (
    snapshot is not None
    and set(snapshot) == ({int(identity) for identity in saved["accounts"]} & cash_ids)
  )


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
    self.cash_accounts = saved.get("cash_accounts") if saved else []

  def add(self, doc: Data, lines: list[Data], cash_ids: set[int]) -> None:
    transfer = is_transfer(doc)
    current = self.cash_accounts is not None and (
      set(self.cash_accounts) == self.accounts.keys() & cash_ids
    )
    for line in lines:
      totals = self.accounts[line["account_id"]]
      side = line["side"]
      base = Fraction(line["base_value"])
      totals[side] += base
      totals["quantity_" + side] += Fraction(line["quantity"])
      if not transfer:
        totals["income_" + side] += base
    self.cash_accounts = sorted(self.accounts.keys() & cash_ids) if current else None
    if current:
      self.adjust_flows(doc, lines, cash_ids, 1)

  def adjust_flows(
    self, doc: Data, lines: list[Data], cash_ids: set[int], sign: int
  ) -> None:
    for _, value, account, code in cash_legs(lines, cash_ids, transfer=is_transfer(doc)):
      key = (account, code)
      amount, count = self.flows.get(key, (Fraction(), 0))
      if count + sign:
        self.flows[key] = (amount + sign * value, count + sign)
      else:
        del self.flows[key]

  def dump(self) -> Data:
    return {
      "cash_accounts": self.cash_accounts,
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
