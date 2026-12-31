from calendar import monthrange
from collections.abc import Iterable
from datetime import date
from fractions import Fraction
import re
from typing import Annotated, Literal, Never, Self

from pydantic import (
  BaseModel,
  BeforeValidator,
  ConfigDict,
  Field,
  StringConstraints,
  model_validator,
)
from pydantic_core import PydanticCustomError

PathID = Annotated[int, Field(gt=0, le=2147483647)]
ID = Annotated[PathID, Field(strict=True)]
Name = Annotated[
  str,
  StringConstraints(
    strip_whitespace=True, min_length=1, max_length=200, pattern=r"^[^\x00]*$"
  ),
]
Code = Annotated[
  str,
  StringConstraints(
    strip_whitespace=True, min_length=1, max_length=80, pattern=r"^[^\x00-\x1f]+$"
  ),
]
Notes = Annotated[str, StringConstraints(max_length=4000, pattern=r"^[^\x00]*$")]


def _exact_amount(value: object) -> object:
  if isinstance(value, int | float):
    raise PydanticCustomError(
      "string_type", 'Amounts must be strings such as "12.34", not numbers'
    )
  return value


Amount = Annotated[
  str,
  StringConstraints(
    strict=True,
    max_length=97,
    pattern=r"^[+-]?[0-9]{1,48}(\.[0-9]{1,48}|/[1-9][0-9]{0,47})?$",
  ),
  BeforeValidator(_exact_amount),
]
Category = Literal["asset", "liability", "equity", "income", "expense", "cost"]
Side = Literal["debit", "credit"]
DraftState = Literal["draft", "held", "excluded"]
VoucherState = Literal["draft", "held", "excluded", "posted", "void"]
INACTIVE_DRAFT_STATES = frozenset({"held", "excluded"})
Metric = Literal["opening", "closing", "debit", "credit", "party_debit", "party_credit"]
ReportKind = Literal["balance-sheet", "income-statement", "cash-flow", "trial-balance"]
# An income statement reports the period's activity, so balances have no meaning there.
INCOME_METRICS = frozenset({"closing", "debit", "credit"})
PERIOD = re.compile(r"([0-9]{4})-(0[1-9]|1[0-2])")


class Input(BaseModel):
  model_config = ConfigDict(extra="forbid")


class BookKey(Input):
  book: ID


class DateWindow(BookKey):
  start: date | None = None
  end: date | None = None

  def window(self) -> tuple[str | None, str | None]:
    if self.start and self.end and self.end < self.start:
      fail("end", "end date must not precede the start date")
    return (
      self.start.isoformat() if self.start else None,
      self.end.isoformat() if self.end else None,
    )


PageOffset = Annotated[int, Field(ge=0)]
PageLimit = Annotated[int, Field(ge=1, le=1000)]


class Page(Input):
  offset: PageOffset = 0
  limit: PageLimit = 100


class VoucherQuery(DateWindow, Page):
  state: VoucherState | None = None


class LedgerQuery(DateWindow, Page):
  account: ID | None = None


class Commodity(Input):
  namespace: Code = "CURRENCY"
  code: Code
  unit: Annotated[int, Field(gt=0, le=10**12)] = 100


class Party(Input):
  name: Name


class Book(Input):
  name: Name
  entity: Name
  base_currency: Commodity
  fiscal_start_month: Annotated[int, Field(ge=1, le=12)] = 1
  template: Code | None = None


class BookSettings(Input):
  name: Name | None = None
  entity: Name | None = None
  fiscal_start_month: Annotated[int, Field(ge=1, le=12)] | None = None


class Account(Input):
  code: Code
  name: Name
  category: Category
  parent_id: ID | None = None
  commodity_id: ID | None = None
  postable: bool = True
  inactive: bool = False
  cash: bool = False
  open_items: bool = False
  cash_flow: Code | None = None

  @model_validator(mode="after")
  def validate_roles(self) -> Self:
    if self.cash and (self.category != "asset" or self.open_items):
      raise ValueError("cash accounts must be assets without open items")
    if self.open_items and self.category not in {"asset", "liability"}:
      raise ValueError("open items require an asset or liability account")
    return self


class DraftBatch(Input):
  transactions: Annotated[list[ID], Field(min_length=1, max_length=1000)]


class AccountPatch(Input):
  open_items: bool | None = None
  name: Name | None = None
  category: Category | None = None
  inactive: bool | None = None
  cash: bool | None = None
  cash_flow: Code | None = None


FinancialExpenseKind = Literal["interest", "other"]


class Line(Input):
  account_id: ID
  side: Side
  value: Amount
  quantity: Amount | None = None
  base_value: Amount | None = None
  memo: Notes = ""
  dimensions: Annotated[dict[Code, ID], Field(max_length=32)] = Field(default_factory=dict)
  cash_flow: Code | None = None
  financial_expense: FinancialExpenseKind | None = None


class Adjustment(Input):
  line: Annotated[int, Field(ge=1)]  # one-based
  amount: Amount
  reason: Name


class Voucher(Input):
  date: date
  memo: Notes = ""
  series: Code = "记"
  reference: Annotated[
    Name | None,
    Field(
      description="Unique source number in this book, prefixed by its issuer, "
      'such as "wechat:4200001234".'
    ),
  ] = None
  currency_id: ID | None = None
  exchange_rate: Amount | None = None
  adjustment: Adjustment | None = None
  created_by: Name | None = None
  checked_by: Name | None = None
  evidence: Annotated[list[ID], Field(max_length=100)] = Field(default_factory=list)
  lines: Annotated[list[Line], Field(max_length=1000)]


class Action(Input):
  reason: Name
  actor: Name | None = None


class DraftReview(Input):
  state: DraftState
  reason: Name
  actor: Name


class DraftPatch(Input):
  memo: Notes | None = None
  append_evidence: Annotated[list[ID], Field(max_length=100)] = Field(default_factory=list)


class Post(Input):
  actor: Name | None = None


class Reverse(Action):
  date: date
  series: Code | None = None


class Transfer(Input):
  account_id: ID
  series: Code = "转"
  actor: Name | None = None


class Evidence(Input):
  block_id: ID


class Reconciliation(Action):
  state: Literal["n", "c", "y"]
  date: date
  evidence_id: ID | None = None


class CashClassification(Action):
  cash_flow: Code | None


class FinancialExpenseClassification(Action):
  financial_expense: FinancialExpenseKind | None


class Settlement(Input):
  source_id: ID
  target_id: ID
  amount: Amount
  actor: Name | None = None


class MappingRule(Input):
  metric: Metric = "closing"
  open_items: bool | None = None
  categories: list[Category] = Field(default_factory=list)
  accounts: list[Code] = Field(default_factory=list)
  prefixes: list[Code] = Field(default_factory=list)
  ranges: list[tuple[Code, Code]] = Field(default_factory=list)
  sign: Literal[-1, 1] = 1

  @model_validator(mode="after")
  def validate_selectors(self) -> Self:
    if not (self.categories or self.accounts or self.prefixes or self.ranges):
      raise ValueError("at least one account selector is required")
    if any(start > end for start, end in self.ranges):
      raise ValueError("invalid code range")
    return self


class ReportLine(Input):
  key: Code = Field(
    description="Stable row identifier; standard template rows use official line numbers."
  )
  label: Name
  rules: list[MappingRule] = Field(default_factory=list, max_length=100)
  terms: dict[Code, Literal[-1, 1]] = Field(
    default_factory=dict,
    max_length=100,
    description="Signed contributions of preceding rows.",
  )
  cash_flows: list[Code] = Field(default_factory=list, max_length=100)
  supplemental: bool = Field(
    default=False,
    description="Excluded from account mapping coverage, may be an official line.",
  )
  cash_sign: Literal[-1, 1] = 1
  builtin: Literal["earnings", "unclassified", "opening_cash", "closing_cash"] | None = None

  @model_validator(mode="after")
  def validate_operation(self) -> Self:
    if (
      sum(bool(value) for value in (self.rules, self.terms, self.cash_flows, self.builtin))
      > 1
    ):
      raise ValueError("a report line uses one operation")
    return self


Totals = Literal[
  "assets",
  "liabilities",
  "equity",
  "liabilities_and_equity",
  "profit",
  "cash_open",
  "cash_net",
  "cash_close",
]


class Definition(Input):
  key: Code
  name: Name
  kind: ReportKind
  rows: list[ReportLine] = Field(max_length=300)
  comparison: Literal["fiscal-opening", "fiscal-flow"] | None = None
  totals: dict[Totals, Code] = Field(default_factory=dict)

  @model_validator(mode="after")
  def validate_order(self) -> Self:
    known: set[str] = set()
    for row in self.rows:
      if row.key in known or row.terms.keys() - known:
        raise ValueError(
          "line keys must be unique and formula terms must refer to earlier lines"
        )
      known.add(row.key)
    for problem in definition_issues(self.kind, [row.model_dump() for row in self.rows]):
      raise ValueError(f"{problem['row']}: {problem['message']}")
    if set(self.totals.values()) - known:
      raise ValueError("totals must identify existing report rows")
    if self.kind != "trial-balance" and not self.rows:
      raise ValueError("report must have at least one row")
    return self


class Problem(Exception):
  def __init__(self, status: int, *issues: dict):
    self.status = status
    self.issues = list(issues)
    super().__init__(str(issues))


def issue(field: str, message: str, *, line: int | None = None, **details) -> dict:
  if line is not None:
    details["line"] = line
  return {"field": field, "message": message, **details}


class Issues(list[dict[str, object]]):
  """Collect all the reasons a posting or import cannot proceed, in reporting order."""

  def add(
    self, field: str, message: str, *, line: int | None = None, **details: object
  ) -> None:
    self.append(issue(field, message, line=line, **details))

  def require_valid(self) -> None:
    if self:
      raise Problem(422, *self)


def fail(field: str, message: str, status: int = 422, **details) -> Never:
  raise Problem(status, issue(field, message, **details))


def definition_issues(kind: str, rows: Iterable[dict]) -> list[dict]:
  """Find rows this statement cannot calculate, in new and stored definitions alike."""
  if kind == "trial-balance":
    return [
      issue("rows", "a trial balance lists every account and takes no rows", row=row["key"])
      for row in rows
    ]
  if kind != "income-statement":
    return []
  return [
    issue(
      "metric",
      f"{rule['metric']} is not available in an income statement",
      row=row["key"],
    )
    for row in rows
    for rule in row["rules"]
    if rule["metric"] not in INCOME_METRICS
  ]


def is_transfer(doc: dict) -> bool:
  """Whether a voucher transfers profit or reverses such a transfer."""
  return "profit_transfer" in (doc.get("kind"), doc.get("original_kind"))


def reverses_reversal(doc: dict) -> bool:
  """Whether this is an old chained reversal, which rebuild_summary can repair."""
  return doc.get("original_kind") == "reversal"


def is_effective(doc: dict, *, reversed_: bool) -> bool:
  """Whether postings stand on their own, rather than cancelling or being cancelled."""
  return doc["state"] == "posted" and doc["kind"] != "reversal" and not reversed_


def exact(value: Fraction) -> str:
  if value.denominator == 1:
    return str(value.numerator)
  denominator = value.denominator
  twos = fives = 0
  while denominator % 2 == 0:
    twos += 1
    denominator //= 2
  while denominator % 5 == 0:
    fives += 1
    denominator //= 5
  if denominator != 1:
    return str(value)
  places = max(twos, fives)
  scaled = abs(value.numerator) * 2 ** (places - twos) * 5 ** (places - fives)
  whole, decimal = divmod(scaled, 10**places)
  return f"{'-' if value < 0 else ''}{whole}.{decimal:0{places}d}"


def signed(line: dict, field: str = "base_value") -> Fraction:
  return Fraction(line[field]) * (1 if line["side"] == "debit" else -1)


def period_bounds(key: str) -> tuple[date, date]:
  match = PERIOD.fullmatch(key)
  if match is None or match[1] == "0000":
    fail("period", "use YYYY-MM")
  year, month = int(match[1]), int(match[2])
  return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def period_for(day: str) -> str:
  return day[:7]
