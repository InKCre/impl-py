"""Accounting's typed Python interface over the REST service's business operations."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from starlette.responses import Response

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  FunctionError,
  ProgramContext,
)

from . import catalog, journal, ledger, reports, settlements
from .domain import (
  ID,
  Action,
  Input,
  Party,
  Post,
  Problem,
  Reverse,
  Settlement,
  Voucher,
)
from .export import export_report
from .graph import Graph


class BookKey(Input):
  book: ID


class VoucherKey(BookKey):
  tx: ID


class DateWindow(BookKey):
  start: date | None = None
  end: date | None = None

  def window(self) -> tuple[str | None, str | None]:
    return ledger.date_strings(self.start, self.end)


class Page(Input):
  offset: Annotated[int, Field(ge=0)] = 0
  limit: Annotated[int, Field(ge=1, le=1000)] = 100


class VoucherQuery(DateWindow, Page):
  state: Literal["draft", "posted", "void"] | None = None


class BalanceQuery(DateWindow):
  quantity: bool = False


class LedgerQuery(DateWindow, Page):
  account: ID | None = None


class PendingQuery(BookKey, Page):
  pass


class PeriodKey(BookKey):
  period: str


class ReportKey(PeriodKey):
  definition: ID


class ReportQuery(ReportKey):
  trace: bool = False


class ExportQuery(ReportKey):
  format: Literal["xlsx", "csv"]


class NewParty(BookKey):
  party: Party


class NewDraft(BookKey):
  voucher: Voucher


class EditDraft(NewDraft):
  tx: ID


class PostVoucher(VoucherKey):
  body: Post = Field(default_factory=Post)


class ReverseVoucher(VoucherKey):
  body: Reverse


class Settle(BookKey):
  body: Settlement


class RevokeSettlement(BookKey):
  settlement: ID
  body: Action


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


class Posting(Record):
  account_id: int
  side: Literal["debit", "credit"]
  value: str
  quantity: str
  base_value: str


class VoucherRecord(VoucherHeader):
  currency_id: int
  reverses_id: int | None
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


class AccountingCall:
  def __init__(self, context: ProgramContext) -> None:
    self.context = context
    self.graph = Graph(context.graph)
    self.books: set[int] = set()
    self.locked: set[int] = set()

  async def prepare_book(self, book: int, *, writes: bool) -> None:
    if writes and book not in self.locked:
      await self.graph.lock(f"book:{book}")
      self.locked.add(book)
    if book not in self.books:
      await self.graph.block(book, "book")
      self.books.add(book)


_functions: list[Function] = []


def expose[T: Input](
  input_model: type[T], output_model: Any, description: str = "", *, writes: bool = False
) -> Callable[[Callable[[AccountingCall, T], Awaitable[Any]]], Callable]:
  def declare(handler: Callable[[AccountingCall, T], Awaitable[Any]]) -> Callable:
    async def invoke(context: ProgramContext, args: T) -> Any:
      call = context.state.get("accounting")
      if call is None:
        call = context.state["accounting"] = AccountingCall(context)
      try:
        if isinstance(args, BookKey):
          await call.prepare_book(args.book, writes=writes)
        return await handler(call, args)
      except Problem as error:
        raise FunctionError(json.dumps(error.issues, ensure_ascii=False)) from error

    _functions.append(
      Function(
        handler.__name__,
        description,
        input_model,
        TypeAdapter(output_model),
        invoke,
        writes,
      )
    )
    return handler

  return declare


@expose(Input, list[BookRecord], "Pass {}.")
async def books(call: AccountingCall, args: Input):
  return await catalog.list_books(call.graph)


@expose(BookKey, list[AccountRecord], "Use postable accounts in voucher lines.")
async def accounts(call: AccountingCall, args: BookKey):
  return await catalog.list_accounts(call.graph, args.book)


@expose(BookKey, list[NamedRecord])
async def parties(call: AccountingCall, args: BookKey):
  return await catalog.list_parties(call.graph, args.book)


@expose(VoucherQuery, Vouchers)
async def vouchers(call: AccountingCall, args: VoucherQuery):
  start, end = args.window()
  return await ledger.search_vouchers(
    call.graph,
    args.book,
    start=start,
    end=end,
    state=args.state,
    offset=args.offset,
    limit=args.limit,
  )


@expose(VoucherKey, VoucherRecord)
async def voucher(call: AccountingCall, args: VoucherKey):
  return await journal.transaction(call.graph, args.book, args.tx)


@expose(BalanceQuery, TrialBalance)
async def balances(call: AccountingCall, args: BalanceQuery):
  start, end = args.window()
  return await ledger.trial_balance(
    call.graph, args.book, start, end, quantity=args.quantity
  )


@expose(LedgerQuery, DetailPage)
async def detail_ledger(call: AccountingCall, args: LedgerQuery):
  start, end = args.window()
  return await ledger.detail(
    call.graph,
    args.book,
    start,
    end,
    account=args.account,
    cash_only=False,
    offset=args.offset,
    limit=args.limit,
  )


@expose(BookKey, list[ReportDefinition])
async def report_definitions(call: AccountingCall, args: BookKey):
  return await catalog.definitions(call.graph, args.book)


@expose(ReportQuery, Report, "Period: YYYY-MM or YYYY.")
async def report(call: AccountingCall, args: ReportQuery):
  return await reports.preview(
    call.graph, args.book, args.definition, args.period, trace=args.trace
  )


@expose(PeriodKey, PeriodStatus, "Period: YYYY-MM.")
async def period_status(call: AccountingCall, args: PeriodKey):
  return await journal.period_status(call.graph, args.book, args.period)


@expose(PendingQuery, PendingPage, "Postings with unsettled amounts.")
async def open_items(call: AccountingCall, args: PendingQuery):
  return await settlements.pending_items(
    call.graph, args.book, offset=args.offset, limit=args.limit
  )


@expose(ExportQuery, Download, "Download link valid for 15 minutes.")
async def export(call: AccountingCall, args: ExportQuery):
  call.context.require_download_origin()
  report = await reports.preview(call.graph, args.book, args.definition, args.period)
  response = await asyncio.to_thread(export_report, report, args.format)
  assert isinstance(response, Response) and isinstance(response.body, bytes)
  return {
    "url": call.context.publish_download(
      response.body,
      response.media_type or "application/octet-stream",
      f"accounting-report.{args.format}",
    )
  }


@expose(
  NewParty, NamedRecord, "Returns the existing party with this name, if any.", writes=True
)
async def create_party(call: AccountingCall, args: NewParty):
  return await catalog.add_party(call.graph, args.book, args.party)


@expose(NewDraft, VoucherRecord, writes=True)
async def create_draft(call: AccountingCall, args: NewDraft):
  return await journal.draft(call.graph, args.book, args.voucher)


@expose(EditDraft, VoucherRecord, "Replaces the entire draft.", writes=True)
async def edit_draft(call: AccountingCall, args: EditDraft):
  return await journal.draft(call.graph, args.book, args.voucher, args.tx)


@expose(VoucherKey, DeletedDraft, writes=True)
async def delete_draft(call: AccountingCall, args: VoucherKey):
  return await journal.delete_draft(call.graph, args.book, args.tx)


@expose(
  PostVoucher,
  VoucherRecord,
  "Show debit and credit lines to the user before posting.",
  writes=True,
)
async def post(call: AccountingCall, args: PostVoucher):
  return await journal.post(call.graph, args.book, args.tx, args.body.actor)


@expose(
  ReverseVoucher,
  VoucherRecord,
  "Use to correct a posted voucher.",
  writes=True,
)
async def reverse(call: AccountingCall, args: ReverseVoucher):
  return await journal.reverse(call.graph, args.book, args.tx, args.body)


@expose(
  Settle,
  SettlementRecord,
  "Match opposing open items for the same account and party.",
  writes=True,
)
async def settle(call: AccountingCall, args: Settle):
  return await settlements.add_settlement(call.graph, args.book, args.body)


@expose(RevokeSettlement, SettlementRecord, writes=True)
async def revoke_settlement(call: AccountingCall, args: RevokeSettlement):
  return await settlements.revoke(call.graph, args.book, args.settlement, args.body)


PROGRAM = ExtensionProgram(
  "Bookkeeping, open items, financial statements and report exports.",
  'The last expression is the script result. Use strings for amounts ("12.34", "1/3") '
  "and YYYY-MM-DD for dates. Use REST to create books, change accounts or report "
  "definitions, close or reopen periods, and import.",
  tuple(_functions),
  write_guide="""\
Use run_extension_action to look up accounts and create a draft. Set the book ID, date
and account codes for your entry. The example uses Small Enterprise CN accounts.
Tag receivable and payable lines with `"dimensions": {"party": party_id}` for settlement.

```python
book = 1
ids = {a["code"]: a["id"] for a in accounting_accounts({"book": book})}
accounting_create_draft({"book": book, "voucher": {"date": "2026-12-10", "lines": [
  {"account_id": ids["1002"], "side": "debit", "value": "1.00"},
  {"account_id": ids["5001"], "side": "credit", "value": "1.00"},
]}})
```""",
)
