"""Validated, non-posting migration inputs shared by balances and reports."""

from collections import defaultdict
from datetime import date
from fractions import Fraction

from pydantic import Field

from .catalog import BookContext
from .domain import ID, Amount, Code, Input, exact, fail
from .graph import Data, Graph, require_node, view


def fiscal_start_for(day: str, month: int) -> date:
  first = date.fromisoformat(day)
  year = first.year - (first.month < month)
  return date(year, month, 1) if year > 0 else date.min


class OpeningBalance(Input):
  account_id: ID
  balance: Amount  # Signed base-currency balance; debit is positive.
  quantity: Amount | None = None
  party_id: ID | None = None


class OpeningTrial(Input):
  date: date  # Opening of this day, after the prior day's closing.
  evidence: list[ID] = Field(min_length=1, max_length=100)
  balances: list[OpeningBalance] = Field(max_length=10000)


class PriorYearComparison(Input):
  period: str
  definition_version: int = Field(ge=1, strict=True)
  evidence: list[ID] = Field(min_length=1, max_length=100)
  rows: dict[Code, Amount] = Field(max_length=300)


async def require_source(graph: Graph, book: int, evidence: list[int]) -> None:
  await graph.require_references(book, evidence, ())
  missing = set(evidence) - await graph.uow.blocks.existing_ids(evidence)
  if missing:
    fail("evidence", "source blocks must exist", 404, ids=sorted(missing))


async def validate_opening(
  graph: Graph,
  context: BookContext,
  opening: OpeningTrial,
  activity: list[tuple[str, str, int]],
  start: str | None,
) -> None:
  day = opening.date.isoformat()
  if start is None or day > start:
    fail("opening_trial.date", "opening date must be on or before the requested start")
  if any(on < day and state in {"posted", "draft", "held"} for on, state, _ in activity):
    fail(
      "opening_trial.date", "ledger activity already exists before this opening date", 409
    )
  book = context.settings["id"]
  await require_source(graph, book, opening.evidence)
  linked = await graph.nodes((), members=[(opening.evidence, "evidence", ("transaction",))])
  for identity, node in linked.items():
    if (
      book in node.targets("book")
      and node.targets("evidence")
      and view(node.block)["state"] in {"posted", "draft", "held"}
    ):
      fail(
        "opening_trial.evidence",
        "opening source is already linked to a voucher; verify it was not entered twice",
        409,
        transaction_id=identity,
      )
  parties = [row.party_id for row in opening.balances if row.party_id is not None]
  nodes = await graph.nodes(parties)
  seen = set()
  total = Fraction()
  for row in opening.balances:
    account = context.accounts.get(row.account_id)
    if account is None or not account["postable"]:
      fail(
        "opening_trial.balances",
        "opening balance requires a postable account",
        account_id=row.account_id,
      )
    if account["category"] in {"income", "expense"}:
      fail(
        "opening_trial.balances",
        "opening balance cannot include income or expense accounts",
        account_id=row.account_id,
      )
    key = (row.account_id, row.party_id)
    if key in seen:
      fail(
        "opening_trial.balances",
        "duplicate account and party balance",
        account_id=row.account_id,
      )
    seen.add(key)
    base = Fraction(row.balance)
    if account["open_items"] and base and row.party_id is None:
      fail(
        "opening_trial.balances",
        "open-item account requires party-level opening balance",
        account_id=row.account_id,
      )
    if row.party_id is not None:
      require_node(nodes, row.party_id, "party", book)
    if account["commodity_id"] == context.settings["base_currency_id"]:
      if row.quantity is not None and Fraction(row.quantity) != base:
        fail(
          "opening_trial.balances",
          "base currency quantity must equal its balance",
          account_id=row.account_id,
        )
    elif row.quantity is None:
      fail(
        "opening_trial.balances",
        "foreign account requires its signed quantity",
        account_id=row.account_id,
      )
    total += base
  if total:
    fail(
      "opening_trial.balances",
      "opening debits and credits must balance",
      difference=exact(total),
    )


def opening_amounts(
  opening: OpeningTrial, *, quantity: bool = False
) -> dict[int, Fraction]:
  amounts: dict[int, Fraction] = defaultdict(Fraction)
  for row in opening.balances:
    amounts[row.account_id] += Fraction(
      row.quantity if quantity and row.quantity is not None else row.balance
    )
  return amounts


def opening_metadata(opening: OpeningTrial) -> Data:
  return opening.model_dump()
