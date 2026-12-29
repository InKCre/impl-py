"""Business results shared by the REST and program interfaces."""

from typing import Literal

from pydantic import BaseModel, ConfigDict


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
  parent_id: int | None


class BalanceValues(BaseModel):
  model_config = ConfigDict(extra="allow")

  opening: str
  debit: str
  credit: str
  closing: str


class BalanceRecord(AccountRecord, BalanceValues):
  pass


class TrialBalance(BaseModel):
  rows: list[BalanceRecord]
  total: BalanceValues


class VoucherHeader(Record):
  date: str
  memo: str
  state: Literal["draft", "posted", "void"]
  series: str
  number: int | None
  reference: str | None = None


class Posting(Record):
  account_id: int
  side: Literal["debit", "credit"]
  value: str
  quantity: str | None  # Unknown until a foreign currency draft is completed.
  base_value: str | None


class VoucherRecord(VoucherHeader):
  currency_id: int
  reverses_id: int | None
  evidence: list[int]
  lines: list[Posting]


class Vouchers(BaseModel):
  rows: list[VoucherHeader]
  total: int


class ReportDefinition(NamedRecord):
  key: str
  kind: str
  version: int


class ReportLine(BaseModel):
  model_config = ConfigDict(extra="allow")

  key: str
  label: str
  value: str


class ReportCheck(BaseModel):
  model_config = ConfigDict(extra="allow")

  key: str
  ok: bool
  difference: str


class Report(BaseModel):
  model_config = ConfigDict(extra="allow")

  definition: ReportDefinition
  period: str
  rows: list[ReportLine]
  checks: list[ReportCheck]
  can_issue: bool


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


class BillImportReceipt(BaseModel):
  source: str
  count: int
  bank_account: str
  start: str
  end: str
  methods: list[str]
  file: int
  added: int
  duplicates: int
  changed_status: int
  unmapped: list[str]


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
  status: Literal["pending", "ready", "draft", "posted", "ignored", "link"]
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


class BillPostResult(BaseModel):
  posted: int
  remaining: int
  first: int | None
  last: int | None


class Download(BaseModel):
  url: str
