from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from fractions import Fraction

from inkcre_core.schemas.info_base.aggregation import (
  AggregateEdge,
  AggregateField,
  AggregateFilter,
  RelationAggregateQuery,
)

from .catalog import list_accounts, load_book
from .domain import exact, fail, is_transfer, period_for, signed
from .graph import Data, Graph, batches, edge, resolver, view
from .monthly import SUMMARY, DateRange, period_coverage, period_documents


@dataclass
class Balance:
  opening: Fraction = Fraction()
  debit: Fraction = Fraction()
  credit: Fraction = Fraction()
  income_debit: Fraction = Fraction()
  income_credit: Fraction = Fraction()

  def add(self, side: str, value: Fraction, *, opening: bool, transfer: bool) -> None:
    """Classify activity as opening or current, and as earned or merely transferred."""
    if opening:
      self.opening += value if side == "debit" else -value
    elif side == "debit":
      self.debit += value
      self.income_debit += Fraction() if transfer else value
    else:
      self.credit += value
      self.income_credit += Fraction() if transfer else value

  @property
  def income_movement(self) -> Fraction:
    return self.income_debit - self.income_credit

  @property
  def closing(self) -> Fraction:
    return self.opening + self.debit - self.credit

  def json(self) -> Data:
    return {
      field: exact(getattr(self, field))
      for field in ("opening", "debit", "credit", "closing")
    }


EDGES = (
  AggregateEdge("account", edge("account"), "out"),
  AggregateEdge("transaction", edge("posting"), "in"),
  AggregateEdge("book", edge("book"), "out", source="transaction"),
)


def posted_filters(book: int) -> tuple[AggregateFilter, ...]:
  return (
    AggregateFilter(AggregateField("book"), "eq", book),
    AggregateFilter(AggregateField("transaction", "state"), "eq", "posted"),
  )


async def chained_reversals(graph: Graph, book: int, end: str) -> list[Data]:
  """Locate vouchers up to a date, recorded before reversing a reversal was refused."""
  rows = await graph.uow.relations.aggregate(
    RelationAggregateQuery(
      edges=(
        AggregateEdge("reversed", edge("reverses"), "out"),
        AggregateEdge("book", edge("book"), "out"),
      ),
      resolvers=(("root", resolver("transaction")),),
      filters=(
        AggregateFilter(AggregateField("book"), "eq", book),
        AggregateFilter(AggregateField(key="original_kind"), "eq", "reversal"),
        AggregateFilter(AggregateField(key="date"), "lte", end),
      ),
      group_by=(AggregateField(), AggregateField(key="date")),
    )
  )
  return [
    {"transaction_id": identity, "period": period_for(str(day))}
    for identity, day in sorted(row.key for row in rows)
  ]


async def account_activity(graph: Graph, book: int, account: int) -> bool:
  rows = await graph.uow.relations.aggregate(
    RelationAggregateQuery(
      edges=EDGES,
      resolvers=(("root", resolver("posting")),),
      filters=(
        *posted_filters(book),
        AggregateFilter(AggregateField("account"), "eq", account),
      ),
    )
  )
  return any(row.count for row in rows)


def monthly_balances(periods: list[Data], start: str | None, amount: str):
  result: defaultdict[int, Balance] = defaultdict(Balance)
  prefix = "quantity_" if amount == "quantity" else ""
  for period in periods:
    for identity, totals in period[SUMMARY].get("accounts", {}).items():
      target = result[int(identity)]
      debit = Fraction(totals[prefix + "debit"])
      credit = Fraction(totals[prefix + "credit"])
      if start is not None and period["start"] < start:
        target.opening += debit - credit
      else:
        target.debit += debit
        target.credit += credit
        if amount == "base_value":
          target.income_debit += Fraction(totals["income_debit"])
          target.income_credit += Fraction(totals["income_credit"])
  return result


async def balances(  # noqa: PLR0913
  graph: Graph,
  book: int,
  start: str | None,
  end: str | None,
  *,
  amount: str = "base_value",
  periods: dict[str, Data] | None = None,
) -> defaultdict[int, Balance]:
  cached, raw = period_coverage(
    await period_documents(graph, book) if periods is None else periods,
    start,
    end,
    include_opening=True,
  )
  result = monthly_balances(cached, start, amount)
  if not raw:
    return result

  day = AggregateField("transaction", "date")
  fields = (AggregateField("account"), AggregateField(key="side"))
  if start is not None:
    fields += (day,)
  if amount == "base_value":
    fields += (
      AggregateField("transaction", "kind"),
      AggregateField("transaction", "original_kind"),
    )
  rows = await graph.uow.relations.aggregate(
    RelationAggregateQuery(
      edges=EDGES,
      resolvers=(("root", resolver("posting")),),
      filters=posted_filters(book),
      filter_groups=tuple(
        (AggregateFilter(day, "gte", first), AggregateFilter(day, "lte", last))
        for first, last in raw
      ),
      group_by=fields,
      sum_field=AggregateField(key=amount),
    )
  )
  for row in rows:
    account, side, *metadata = row.key
    total = row.total
    assert isinstance(account, int) and total is not None
    opening = False
    if start is not None:
      posting_day, *metadata = metadata
      assert isinstance(posting_day, str)
      opening = posting_day < start
    result[account].add(
      str(side),
      total,
      opening=opening,
      # Earnings exist only in the base currency.
      transfer=amount != "base_value"
      or is_transfer(dict(zip(("kind", "original_kind"), metadata, strict=True))),
    )
  return result


async def trial_balance(
  graph: Graph, book: int, start: str | None, end: str | None, *, quantity: bool = True
) -> Data:
  context = await load_book(graph, book)
  values = await balances(graph, book, start, end, periods=context.periods)
  quantities = (
    await balances(graph, book, start, end, amount="quantity", periods=context.periods)
    if quantity
    else None
  )
  totals = Balance()
  for value in values.values():
    totals.opening += value.opening
    totals.debit += value.debit
    totals.credit += value.credit
  rows = [
    {
      **account,
      **values[account["id"]].json(),
      **({"quantity": quantities[account["id"]].json()} if quantities is not None else {}),
    }
    for account in context.accounts.values()
  ]
  return {"rows": rows, "total": totals.json()}


async def headers(  # noqa: PLR0913
  graph: Graph,
  book: int,
  *,
  start: str | None = None,
  end: str | None = None,
  state: str | None = "posted",
  ranges: Collection[DateRange] | None = None,
) -> list[Data]:
  rows = await graph.uow.blocks.get_incoming_blocks(
    book,
    edge("book"),
    resolvers=(resolver("transaction"),),
    json_ranges=("date", ranges) if ranges is not None else None,
  )
  result = []
  for row in rows:
    doc = view(row)
    if (
      (state is None or doc["state"] == state)
      and (start is None or doc["date"] >= start)
      and (end is None or doc["date"] <= end)
    ):
      result.append(doc)
  return sorted(
    result, key=lambda doc: (doc["date"], doc["series"], doc["number"] or 0, doc["id"])
  )


def date_strings(start: date | None, end: date | None) -> tuple[str | None, str | None]:
  if start is not None and end is not None and end < start:
    fail("end", "end date must not precede the start date")
  return (
    start.isoformat() if start is not None else None,
    end.isoformat() if end is not None else None,
  )


async def search_vouchers(  # noqa: PLR0913
  graph: Graph,
  book: int,
  *,
  start: str | None,
  end: str | None,
  state: str | None,
  offset: int,
  limit: int,
) -> Data:
  rows, total = await graph.uow.blocks.incoming_json_page(
    book,
    edge("book"),
    resolver("transaction"),
    filters=(("state", "eq", state), ("date", "gte", start), ("date", "lte", end)),
    order_by=(("date", "text"), ("series", "text"), ("number", "number")),
    offset=offset,
    limit=limit,
  )
  return {"rows": [view(row) for row in rows], "total": total}


type Entry = tuple[Data, list[Data], list[int]]


async def entries(
  graph: Graph, docs: list[Data], *, evidence: bool = False, dimensions: bool = True
):
  for batch in batches(docs):
    ids = [doc["id"] for doc in batch]
    nodes = await graph.nodes(ids)
    postings = await graph.postings(ids, dimensions=dimensions, nodes=nodes)
    for doc in batch:
      identity = doc["id"]
      files = sorted(nodes[identity].targets("evidence")) if evidence else []
      yield doc, postings[identity], files


async def detail(  # noqa: PLR0913
  graph: Graph,
  book: int,
  start: str | None,
  end: str | None,
  *,
  account: int | None,
  cash_only: bool,
  offset: int,
  limit: int,
) -> Data:
  docs = await headers(graph, book, start=start, end=end)
  accounts = await list_accounts(graph, book)
  if account is not None and account not in {item["id"] for item in accounts}:
    fail("account_id", "not found in this book", 404)
  selected = (
    {account}
    if account is not None
    else {item["id"] for item in accounts if item["cash"]}
    if cash_only
    else {item["id"] for item in accounts}
  )
  items = []
  matched = 0
  opening = await balances(graph, book, start, end) if start is not None else {}
  running = defaultdict(
    Fraction,
    {identity: opening[identity].opening for identity in selected if identity in opening},
  )
  async for doc, postings, files in entries(graph, docs, evidence=True):
    for line in postings:
      identity = line["account_id"]
      if identity not in selected:
        continue
      running[identity] += signed(line)
      if matched >= offset:
        if len(items) == limit:
          return {"rows": items, "next_offset": offset + limit}
        items.append(
          {
            "transaction": doc,
            "posting": line,
            "evidence": files,
            "running_balance": exact(running[identity]),
          }
        )
      matched += 1
  return {"rows": items, "next_offset": None}


def add_party_totals(result, lines: list[Data], account_ids: set[int]) -> None:
  for line in lines:
    if line["account_id"] in account_ids:
      result[line["account_id"]][line["dimensions"].get("party")] += signed(line)


async def party_totals(graph: Graph, book: int, account_ids: set[int], end: str | None):
  result = defaultdict(lambda: defaultdict(Fraction))
  if not account_ids:
    return result
  docs = await headers(graph, book, end=end)
  async for _, lines, _ in entries(graph, docs):
    add_party_totals(result, lines, account_ids)
  return result


async def receivables(graph: Graph, book: int, end: str | None) -> Data:
  accounts = {row["id"] for row in await list_accounts(graph, book) if row["open_items"]}
  totals = await party_totals(graph, book, accounts, end)
  return {
    "rows": [
      {"account_id": account, "party_id": party, "balance": exact(value)}
      for account, parties in totals.items()
      for party, value in parties.items()
    ]
  }


async def general(
  graph: Graph, book: int, start: str | None, end: str | None, account: int | None
) -> Data:
  rows = (await trial_balance(graph, book, start, end, quantity=False))["rows"]
  if account is not None:
    rows = [row for row in rows if row["id"] == account]
    if not rows:
      fail("account_id", "not found in this book", 404)
  return {"rows": rows}
