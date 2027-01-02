"""Bring a verified fiscal opening into the journal without inventing prior-year flows."""

from datetime import date, timedelta
from fractions import Fraction

from pydantic import Field

from . import journal, reports
from .catalog import load_book
from .domain import ID, Input, Line, Name, Voucher, exact, fail
from .graph import Data, Graph, require_node, view
from .ledger import voucher_activity
from .migration import OpeningTrial, PriorYearComparison, fiscal_start_for, validate_opening


class ArchivedFlow(Input):
  definition: ID
  comparison: PriorYearComparison


class OpeningData(Input):
  opening: OpeningTrial
  comparisons: list[ArchivedFlow] = Field(default_factory=list, max_length=100)
  actor: Name | None = None


async def prepare(graph: Graph, book: int, request: OpeningData) -> Data:
  opening = request.opening
  context = await load_book(graph, book, ids=[a.definition for a in request.comparisons])
  day = opening.date
  if day == date.min or day != fiscal_start_for(
    day.isoformat(), context.settings["fiscal_start_month"]
  ):
    fail(
      "opening.date", "opening must be the first day of a fiscal year with a preceding day"
    )
  closing = (day - timedelta(days=1)).isoformat()
  activity = await voucher_activity(graph, book, closing)
  await validate_opening(graph, context, opening, activity, day.isoformat())
  archives = {}
  evidence = set(opening.evidence)
  for item in request.comparisons:
    definition = view(
      require_node(context.nodes, item.definition, "report_definition", book).block
    )
    key = str(item.definition)
    if definition.get("comparison") != "fiscal-flow" or key in archives:
      fail("comparisons", "supply each annual flow definition at most once")
    span = reports.window(context.settings, f"{day.year - 1:04d}")
    await reports.archived_comparison(
      graph, context, definition, item.comparison, span, activity
    )
    archives[key] = item.comparison.model_dump(mode="json")
    evidence.update(item.comparison.evidence)
  lines = []
  for row in opening.balances:
    amount = Fraction(row.balance)
    account = context.accounts[row.account_id]
    if account["commodity_id"] != context.settings["base_currency_id"]:
      fail("opening.balances", "opening voucher supports base-currency accounts only")
    if amount:
      lines.append(
        Line(
          account_id=row.account_id,
          side="debit" if amount > 0 else "credit",
          value=exact(abs(amount)),
          dimensions={"party": row.party_id} if row.party_id else {},
        )
      )
  if not lines:
    fail("opening.balances", "at least one nonzero balance is required")
  return await journal.draft(
    graph,
    book,
    Voucher(
      date=day - timedelta(days=1),
      series="期初",
      created_by=request.actor,
      reference=f"opening:{day.isoformat()}",
      evidence=sorted(evidence),
      memo=f"{day.isoformat()} 账簿启用余额（上期末结转，不代表当期收付）",
      lines=lines,
    ),
    kind="opening",
    extra={"flow_comparisons": archives},
  )
