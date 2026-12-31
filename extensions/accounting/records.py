"""Business results shared by the REST and program interfaces."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .domain import VoucherState
from .migration import OpeningTrial, PriorYearComparison


class Record(BaseModel):
  model_config = ConfigDict(extra="allow")

  id: int


class NamedRecord(Record):
  name: str


class BookRecord(NamedRecord):
  entity: str
  base_currency_id: int


class AccountRecord(NamedRecord):
  code: str
  category: str
  postable: bool
  inactive: bool
  cash: bool
  open_items: bool
  parent_id: int | None


class BalanceValues(BaseModel):
  model_config = ConfigDict(extra="allow")

  opening: str
  debit: str
  credit: str
  closing: str


class BalanceRecord(AccountRecord, BalanceValues):
  pass


class VoucherCounts(BaseModel):
  posted: int
  draft: int
  held: int
  excluded: int


class ExcludedTrialDraft(BaseModel):
  id: int
  date: str
  reason: Literal["held", "excluded", "incomplete_amounts"]


BalanceBasis = Literal[
  "recorded_history", "recorded_movements_only", "sourced_opening_trial"
]
ComparisonBasis = Literal[
  "recorded_activity",
  "missing_recorded_activity",
  "sourced_opening_trial",
  "sourced_prior_year",
]


class AccountingScope(BaseModel):
  basis: Literal["posted", "posted_with_drafts"]
  start: str | None
  end: str | None
  opening: VoucherCounts
  period: VoucherCounts
  opening_status: Literal["unbounded", "prior_posted_activity", "no_prior_posted_activity"]
  first_posted_date: str | None = None
  balance_basis: BalanceBasis | None = None
  fiscal_opening_basis: BalanceBasis | None = None
  opening_trial: OpeningTrial | None = None
  period_closed: bool | None
  locked_through: str | None
  included_draft_ids: list[int] | None = None
  excluded_drafts: list[ExcludedTrialDraft] | None = None


class TrialBalance(BaseModel):
  rows: list[BalanceRecord]
  total: BalanceValues
  scope: AccountingScope


class VoucherHeader(Record):
  date: str
  memo: str
  state: VoucherState
  series: str
  number: int | None
  reference: str | None = None


class Posting(Record):
  account_id: int
  side: Literal["debit", "credit"]
  value: str
  quantity: str | None  # Unknown until a foreign currency draft is completed.
  base_value: str | None
  position: int
  memo: str = ""
  dimensions: dict[str, int]
  cash_flow: str | None = None
  financial_expense: Literal["interest", "other"] | None = None


class VoucherRecord(VoucherHeader):
  currency_id: int
  reverses_id: int | None
  evidence: list[int]
  lines: list[Posting]


class DraftValidation(Record):
  valid: bool
  issues: list[dict]
  warnings: list[dict]
  adjustment: dict | None


class VoucherSummary(VoucherHeader):
  currency_id: int
  debit: str
  credit: str
  evidence_count: int
  party_ids: list[int]


class Vouchers(BaseModel):
  rows: list[VoucherSummary]
  total: int


class ReportDefinition(NamedRecord):
  key: str
  kind: str
  version: int


class ReportLine(BaseModel):
  model_config = ConfigDict(extra="allow")

  key: str = Field(description="Stable row key for lookups and voucher traces.")
  label: str = Field(description="Display label.")
  value: str = Field(description="Exact monetary amount in the book's base currency.")
  role: Literal["statement", "calculation", "diagnostic", "account"] = Field(
    default="statement",
    description="Statement item (including official supplementary detail), intermediate "
    "calculation, diagnostic item, or trial-balance account.",
  )
  line_number: int | None = Field(
    default=None,
    description="Official small-enterprise statement line number, if applicable.",
  )
  accounts: list[int] = Field(
    default_factory=list, description="Account IDs directly matched by the row's rules."
  )
  comparison: str | None = Field(
    default=None, description="Exact comparison-column amount."
  )
  draft_difference: str | None = Field(
    default=None, description="Trial amount minus posted amount, when including drafts."
  )
  comparison_draft_difference: str | None = Field(
    default=None, description="Comparison-column trial amount minus posted amount."
  )
  opening_trial_difference: str | None = Field(
    default=None, description="Change due to the supplied opening balance trial."
  )
  comparison_opening_trial_difference: str | None = Field(
    default=None, description="Comparison-column change due to the opening balance trial."
  )


class ReportCheck(BaseModel):
  model_config = ConfigDict(extra="allow")

  key: str
  ok: bool
  difference: str = Field(
    description="Exact signed mismatch or shortfall; zero when balanced."
  )
  line: str | None = Field(default=None, description="Left-hand statement row key.")
  operator: Literal["=", ">="] | None = None
  terms: dict[str, Literal[-1, 1]] | None = Field(
    default=None, description="Signed row keys on the right of a statement relation."
  )
  left_value: str | None = None
  right_value: str | None = None


class Report(BaseModel):
  model_config = ConfigDict(extra="allow")

  definition: ReportDefinition
  period: str
  rows: list[ReportLine]
  checks: list[ReportCheck]
  can_issue: bool
  # Previously issued snapshots have no coverage metadata.
  scope: AccountingScope | None = None
  comparison_scope: AccountingScope | None = None
  comparison_basis: ComparisonBasis | None = None
  prior_year: PriorYearComparison | None = None
  reconciliation_ok: bool | None = None
  issue_blockers: list[str] | None = None


class IssueReceipt(BaseModel):
  id: int
  issued_at: str
  period: str
  definition: ReportDefinition


class IssuedReport(Report, IssueReceipt):
  pass


class PeriodStatus(BaseModel):
  model_config = ConfigDict(extra="allow")

  key: str
  closed: bool
  accepts_postings: bool


class DetailRow(BaseModel):
  transaction: VoucherHeader
  posting: Posting
  evidence: list[int]
  running_balance: str


class DetailPage(BaseModel):
  rows: list[DetailRow]
  next_offset: int | None


class PartyBalance(BaseModel):
  account_id: int
  account_code: str
  account_name: str
  party_id: int | None
  party_name: str | None
  party_missing: bool
  open_items: bool = Field(description="Whether settlement is enabled on this account.")
  balance: str = Field(description="Debit minus credit, including drafts if requested.")
  posted_balance: str
  draft_difference: str | None = None


class PartyBalances(BaseModel):
  rows: list[PartyBalance]
  scope: AccountingScope = Field(
    description="Voucher coverage for the selected book and end date."
  )


class PendingItem(Record):
  transaction_id: int
  account_id: int
  party_id: int
  remaining: str


class PendingPage(BaseModel):
  rows: list[PendingItem]
  next_offset: int | None


class SettlementRecord(Record):
  amount: str


class DeletedDraft(Record):
  deleted: bool


class BillStatementFile(BaseModel):
  source: str
  format: str
  count: int
  bank_account: str
  bank_account_source: Literal["file", "provided"] | None
  start: str
  end: str
  first_transaction_date: str | None
  last_transaction_date: str | None
  opening_balance: str | None
  closing_balance: str | None
  methods: list[str]
  file: int


class BillInspection(BillStatementFile):
  warnings: list[str]


class BillImportReceipt(BillInspection):
  added: int
  duplicates: int
  changed_status: int
  unmapped: list[str]


class BillInterval(BaseModel):
  start: str
  end: str


class BillAccountCoverage(BaseModel):
  bank_account: str
  covered: list[BillInterval]
  gaps: list[BillInterval]
  files: list[BillStatementFile]


class BillCoverage(BillInterval):
  accounts: list[BillAccountCoverage]


class BillMethodMappings(BaseModel):
  methods: dict[str, int]


class BillSummaryGroup(BaseModel):
  key: str
  count: int
  amount: str


class BillSummaryGroups(BaseModel):
  groups: list[BillSummaryGroup]
  total_groups: int
  other_count: int
  other_amount: str


class BillSummary(BaseModel):
  inferred: int
  statuses: BillSummaryGroups
  pending_reasons: BillSummaryGroups
  by: str
  subjects: BillSummaryGroups


class BillPreviewSummary(BaseModel):
  total: int
  summary: BillSummary
  token: str


class BillReviewItem(BaseModel):
  model_config = ConfigDict(extra="allow")

  id: int
  source: str
  at: str
  kind: str
  name: str
  party: str
  amount: str
  direction: str
  method: str
  status: str
  status_file: int | None


class BillProposalLine(BaseModel):
  model_config = ConfigDict(extra="allow")

  account_id: int
  side: Literal["debit", "credit"]
  value: str
  memo: str


class BillProposal(BaseModel):
  model_config = ConfigDict(extra="allow")

  date: str
  memo: str
  reference: str
  evidence: list[int]
  lines: list[BillProposalLine]


class BillDuplicate(BaseModel):
  row: int
  vouchers: list[int]


class BillReviewRow(BaseModel):
  model_config = ConfigDict(extra="allow")

  date: str
  status: Literal[
    "pending", "ready", "draft", "held", "excluded", "posted", "ignored", "link"
  ]
  reason: str
  voucher: int | None
  ownership_conflict: bool
  conflicting_vouchers: list[int]
  attach: list[int]
  shared_attach: dict[int, list[int]]
  attachments: dict[int, list[int]]
  shared_bank: int | None
  differences: dict[int, dict[str, dict[int, str]]]
  duplicates: list[BillDuplicate]
  vouchers: list[int]
  confirmed_independent: bool
  confirmed_ignore: bool
  proposal: BillProposal | None
  inferred: list[str]
  unmapped: list[str]
  primary_count: int
  items: list[BillReviewItem]


class BillPreviewDetail(BaseModel):
  rows: list[BillReviewRow]
  token: str
  total: int
  methods: dict[str, int]


BillPreviewResult = BillPreviewDetail | BillPreviewSummary


class BillGeneratedDraft(BaseModel):
  id: int
  evidence: list[int]


class BillGenerateDetail(BaseModel):
  drafts: list[BillGeneratedDraft]
  linked: list[int]


class BillGeneratePostedDetail(BillGenerateDetail):
  posted: int


class BillGenerateBatch(BaseModel):
  generated: int
  linked: int
  posted: int
  next_token: str | None


BillGenerateResult = BillGeneratePostedDetail | BillGenerateDetail | BillGenerateBatch


class SkippedBillDraft(BaseModel):
  id: int
  state: Literal["held", "excluded"]


class BillPostResult(BaseModel):
  posted: int
  remaining: int
  first: int | None
  last: int | None
  skipped: list[SkippedBillDraft] = []


class Download(BaseModel):
  url: str
  reconciliation_ok: bool
  failed_checks: list[ReportCheck]
  can_issue: bool | None = None
  issue_blockers: list[str] | None = None
  scope: AccountingScope | None = None
  comparison_scope: AccountingScope | None = None
  comparison_basis: ComparisonBasis | None = None
  prior_year: PriorYearComparison | None = None
