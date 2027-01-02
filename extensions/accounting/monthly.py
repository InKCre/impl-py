"""Rebuildable whole-month summaries derived from posted vouchers."""

from collections import defaultdict
from fractions import Fraction

from .domain import exact, is_transfer, period_bounds, period_for, signed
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


def accepts_postings(periods: dict[str, Data], key: str) -> bool:
  """Closing a month also stops postings to every earlier month."""
  return all(
    key > month
    for month, period in periods.items()
    if period["closed"] or period.get("opening_voucher")
  )


type DateRange = tuple[str, str]


def period_coverage(
  periods: dict[str, Data],
  start: str | None,
  end: str | None,
  *,
  include_opening: bool = False,
  cash_ids: set[int] | None = None,
) -> tuple[list[Data], list[DateRange]]:
  """Use whole, valid summaries and scan only the remaining inclusive ranges."""
  lower = None if include_opening else start
  raw = {}

  def clipped(first: str, last: str) -> DateRange:
    return (
      max(first, lower) if lower is not None else first,
      min(last, end) if end is not None else last,
    )

  for day, opening_boundary in ((start, True), (end, False)):
    if day is None:
      continue
    key = period_for(day)
    first, last = (item.isoformat() for item in period_bounds(key))
    if day != (first if opening_boundary else last):
      raw[key] = clipped(first, last)

  # Posting and import create a period document for every active month.
  cached = []
  for key, period in periods.items():
    first, last = period["start"], period["end"]
    if (
      key in raw
      or (lower is not None and last < lower)
      or (end is not None and first > end)
    ):
      continue
    summary = period.get(SUMMARY)
    if summary is None or (cash_ids is not None and not flows_current(summary, cash_ids)):
      raw[key] = clipped(first, last)
    else:
      cached.append(period)
  return cached, sorted(raw.values())
