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


class Download(BaseModel):
  url: str
