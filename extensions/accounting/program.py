"""Accounting's typed Python interface over the REST service's business operations."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
import json
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  FunctionError,
  ProgramContext,
)

from . import bills, catalog, journal, ledger, opening, reports, settlements
from .domain import (
  ID,
  Action,
  FinancialExpenseClassification,
  Book,
  Commodity,
  DraftPatch,
  DraftReview,
  DraftBatch,
  Name,
  Input,
  Party,
  Post,
  Problem,
  Reverse,
  Settlement,
  Transfer,
  Voucher,
  VoucherState,
)
from .export import export_report
from .graph import Data, Graph, resolver
from .migration import OpeningTrial, PriorYearComparison
from .records import (
  AccountRecord,
  BillCoverage,
  BillInspection,
  BookRecord,
  DeletedDraft,
  DraftValidation,
  DetailPage,
  Download,
  IssuedReport,
  IssueReceipt,
  NamedRecord,
  PartyBalances,
  PendingPage,
  PeriodStatus,
  Report,
  ReportDefinition,
  SettlementRecord,
  TrialBalance,
  VoucherRecord,
  Vouchers,
)


class ListBooks(Input):
  pass


class BookKey(Input):
  book: ID


class OpeningDraft(BookKey, opening.OpeningData):
  pass


class ValidateDrafts(BookKey, DraftBatch):
  pass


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
  state: VoucherState | None = None


class BalanceQuery(DateWindow):
  quantity: bool = False
  include_drafts: bool = False
  opening_trial: OpeningTrial | None = None


class LedgerQuery(DateWindow, Page):
  account: ID | None = None


class PartyBalanceQuery(BookKey):
  end: date | None = None
  account: ID | None = None
  party: ID | None = None
  include_drafts: bool = False


class PendingQuery(BookKey, Page):
  pass


class PeriodKey(BookKey):
  period: str


class ReportKey(PeriodKey):
  definition: ID


class ReportQuery(ReportKey):
  trace: bool = False
  include_drafts: bool = False
  opening_trial: OpeningTrial | None = None
  prior_year: PriorYearComparison | None = None


class DefinitionsQuery(BookKey):
  detail: bool = False


class IssueReport(ReportKey):
  previous: ID | None = None


class IssuedKey(BookKey):
  report: ID


class IssuedQuery(IssuedKey):
  trace: bool = False


ExportFormat = Literal["xlsx", "csv"]


class ExportQuery(ReportKey):
  format: ExportFormat
  include_drafts: bool = False
  opening_trial: OpeningTrial | None = None
  prior_year: PriorYearComparison | None = None


class IssuedExport(IssuedKey):
  format: ExportFormat


class ProfitTransfer(PeriodKey):
  body: Transfer


class ClosePeriod(PeriodKey):
  body: Action


class NewParty(BookKey):
  party: Party


class NewDraft(BookKey):
  voucher: Voucher


class EditDraft(NewDraft):
  tx: ID


class PatchDraft(VoucherKey):
  body: DraftPatch


class ReviewDraft(VoucherKey):
  body: DraftReview


class PostVoucher(VoucherKey):
  body: Post = Field(default_factory=Post)


class FinancialExpenseChange(VoucherKey):
  posting: ID
  body: FinancialExpenseClassification


class ReverseVoucher(VoucherKey):
  body: Reverse


class Settle(BookKey):
  body: Settlement


class RevokeSettlement(BookKey):
  settlement: ID
  body: Action


class AccountingCall:
  def __init__(self, context: ProgramContext, allowed: frozenset[int] | None) -> None:
    self.context = context
    self.allowed = allowed
    self.graph = Graph(context.graph, restrict_references=allowed is not None)
    self.books: set[int] = set()
    self.locked: set[int] = set()

  async def prepare_book(self, book: int, *, writes: bool) -> None:
    if self.allowed is not None and book not in self.allowed:
      raise FunctionError("Book not available to this Sink")
    if writes and book not in self.locked:
      await self.graph.lock_book(book)
      self.locked.add(book)
    if book not in self.books:
      await self.graph.block(book, "book")
      self.books.add(book)


_functions: list[Function] = []
_scoped: list[Callable[[frozenset[int]], Function]] = []


def expose[T: Input](
  input_model: type[T], output_model: Any, description: str = "", *, writes: bool = False
) -> Callable[[Callable[[AccountingCall, T], Awaitable[Any]]], Callable]:
  def declare(handler: Callable[[AccountingCall, T], Awaitable[Any]]) -> Callable:
    output = TypeAdapter(output_model)

    def bind(allowed: frozenset[int] | None) -> Function[T]:
      async def invoke(context: ProgramContext, args: T) -> Any:
        call = context.state.get("accounting")
        if call is None:
          call = context.state["accounting"] = AccountingCall(context, allowed)
        try:
          if isinstance(args, (BookKey, bills.BillBook)):
            await call.prepare_book(args.book, writes=writes)
          return await handler(call, args)
        except Problem as error:
          # Do not distinguish a foreign object from a missing one.
          if allowed is not None and error.status == 404:
            raise FunctionError("Object not found in this book") from error
          raise FunctionError(json.dumps(error.issues, ensure_ascii=False)) from error

      return Function(handler.__name__, description, input_model, output, invoke, writes)

    _functions.append(bind(None))
    # BookKey handlers use book-owned business objects. Other interfaces must
    # explicitly opt in. In particular, importing an arbitrary file is unsafe.
    if issubclass(
      input_model,
      (
        BookKey,
        ListBooks,
        bills.Coverage,
        bills.PaymentMethods,
        bills.Preview,
        bills.PostBills,
      ),
    ):
      _scoped.append(bind)
    return handler

  return declare


@expose(ListBooks, list[BookRecord])
async def books(call: AccountingCall, args: ListBooks):
  if call.allowed is None:
    return await catalog.list_books(call.graph)
  return [
    catalog.book_view(node)
    for node in (await call.graph.nodes(call.allowed)).values()
    if node.block.resolver == resolver("book")
  ]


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


@expose(
  ValidateDrafts,
  list[DraftValidation],
  "Check drafts for errors and settlement warnings before posting.",
)
async def validate_drafts(call: AccountingCall, args: ValidateDrafts):
  return await journal.validate_drafts(call.graph, args.book, args.transactions)


@expose(VoucherKey, VoucherRecord)
async def voucher(call: AccountingCall, args: VoucherKey):
  return await journal.transaction(call.graph, args.book, args.tx)


@expose(
  BalanceQuery,
  TrialBalance,
  "Use include_drafts=True for a non-posting trial with draft differences and exclusions. "
  "Supply opening_trial for a sourced, balanced opening on or before start. "
  "Inspect fiscal_opening_basis and first_posted_date for first-year coverage.",
)
async def balances(call: AccountingCall, args: BalanceQuery):
  start, end = args.window()
  return await ledger.trial_balance(
    call.graph,
    args.book,
    start,
    end,
    quantity=args.quantity,
    include_drafts=args.include_drafts,
    opening_trial=args.opening_trial,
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


@expose(
  DefinitionsQuery,
  list[ReportDefinition],
  "List report definitions. Use detail=True for their row rules.",
)
async def report_definitions(call: AccountingCall, args: DefinitionsQuery):
  return await catalog.definitions(call.graph, args.book, detail=args.detail)


@expose(
  ReportQuery,
  Report,
  "YYYY-MM, fiscal YYYY-Q1 to Q4, or YYYY. Check scope and issue_blockers. "
  "Use include_drafts=True for a trial that cannot be issued. "
  "Supply opening_trial with full signed opening balances at the fiscal year start. "
  "For annual flow or fiscal opening statements prior_year can supply all archive rows. "
  "Check comparison_basis; missing_recorded_activity means the comparison is unknown.",
)
async def report(call: AccountingCall, args: ReportQuery):
  return await reports.preview(
    call.graph,
    args.book,
    args.definition,
    args.period,
    trace=args.trace,
    include_drafts=args.include_drafts,
    opening_trial=args.opening_trial,
    prior_year=args.prior_year,
  )


@expose(PeriodKey, PeriodStatus, "YYYY-MM. Closing also locks prior months.")
async def period_status(call: AccountingCall, args: PeriodKey):
  return await journal.period_status(call.graph, args.book, args.period)


@expose(
  PartyBalanceQuery,
  PartyBalances,
  "Debit minus credit by party, including unassigned balances and accounts without "
  "settlement. Use include_drafts=True for a trial.",
)
async def party_balances(call: AccountingCall, args: PartyBalanceQuery):
  return await ledger.party_balances(
    call.graph,
    args.book,
    args.end.isoformat() if args.end is not None else None,
    account=args.account,
    party=args.party,
    include_drafts=args.include_drafts,
  )


@expose(PendingQuery, PendingPage, "Postings with unsettled amounts.")
async def open_items(call: AccountingCall, args: PendingQuery):
  return await settlements.pending_items(
    call.graph, args.book, offset=args.offset, limit=args.limit
  )


@expose(
  ExportQuery,
  Download,
  "Report period. 15-minute link. Trials preserve their basis and differences in the file.",
)
async def export(call: AccountingCall, args: ExportQuery):
  report = await reports.preview(
    call.graph,
    args.book,
    args.definition,
    args.period,
    include_drafts=args.include_drafts,
    opening_trial=args.opening_trial,
    prior_year=args.prior_year,
  )
  return await download(call, report, args.format)


async def download(call: AccountingCall, report: Data, format_: ExportFormat):
  file = await asyncio.to_thread(export_report, report, format_)
  failed = [item for item in report["checks"] if not item["ok"]]
  return {
    "url": await call.context.publish_download(file.body, file.media_type, file.name),
    "reconciliation_ok": not failed,
    "failed_checks": failed,
    **{
      field: report.get(field)
      for field in (
        "can_issue",
        "issue_blockers",
        "scope",
        "comparison_scope",
        "comparison_basis",
        "prior_year",
      )
    },
  }


@expose(PeriodKey, list[IssueReceipt], "Recover saved report IDs by period, newest first.")
async def issued_reports(call: AccountingCall, args: PeriodKey):
  return await reports.issued_reports(call.graph, args.book, args.period)


@expose(IssuedQuery, IssuedReport, "Read a saved report by ID. Use trace=True for entries.")
async def issued_report(call: AccountingCall, args: IssuedQuery):
  report = await reports.issued_report(call.graph, args.book, args.report)
  if not args.trace:
    report.pop("trace", None)
    report.pop("comparison_trace", None)
  return report


@expose(IssuedExport, Download, "Export the saved figures. Link valid for 15 minutes.")
async def export_issued_report(call: AccountingCall, args: IssuedExport):
  report = await reports.issued_report(call.graph, args.book, args.report)
  return await download(call, report, args.format)


@expose(
  FinancialExpenseChange,
  Data,
  "Classify a posted expense posting as interest or other, or clear its classification. "
  "Requires review of source evidence.",
  writes=True,
)
async def classify_financial_expense(call: AccountingCall, args: FinancialExpenseChange):
  return await journal.classify_financial_expense(
    call.graph, args.book, args.tx, args.posting, args.body
  )


@expose(
  ProfitTransfer,
  VoucherRecord | None,
  "YYYY-MM and a postable equity account. Review the cumulative transfer draft before "
  "accounting_post. None if no balance.",
  writes=True,
)
async def profit_transfer(call: AccountingCall, args: ProfitTransfer):
  draft = await journal.profit_transfer(
    call.graph, args.book, args.period, args.body, reject_pending=True
  )
  return draft if draft["lines"] else None


@expose(
  ClosePeriod,
  PeriodStatus,
  "After approval, close through YYYY-MM. Check accounting_period_status before retrying.",
  writes=True,
)
async def close_period(call: AccountingCall, args: ClosePeriod):
  return await journal.change_period(
    call.graph, args.book, args.period, args.body, close=True
  )


@expose(
  IssueReport,
  IssueReceipt,
  "Check accounting_report first. Only for deliberate reissue set previous to the latest "
  "saved ID for this definition and period.",
  writes=True,
)
async def issue_report(call: AccountingCall, args: IssueReport):
  report = await reports.issue_report(
    call.graph, args.book, args.definition, args.period, previous=args.previous
  )
  return reports.issue_receipt(report)


@expose(
  NewParty, NamedRecord, "Returns the existing party with this name, if any.", writes=True
)
async def create_party(call: AccountingCall, args: NewParty):
  return await catalog.add_party(call.graph, args.book, args.party)


@expose(
  OpeningDraft,
  VoucherRecord,
  "Create a fiscal opening draft from opening_trial balances (opening) and optional "
  "comparisons=[{definition, comparison: prior_year}]. Base currency. Review first.",
  writes=True,
)
async def opening_draft(call: AccountingCall, args: OpeningDraft):
  return await opening.prepare(call.graph, args.book, args)


@expose(NewDraft, VoucherRecord, writes=True)
async def create_draft(call: AccountingCall, args: NewDraft):
  return await journal.draft(call.graph, args.book, args.voucher)


@expose(
  EditDraft,
  VoucherRecord,
  "Edits the draft, retaining unchanged posting IDs and an omitted reference.",
  writes=True,
)
async def edit_draft(call: AccountingCall, args: EditDraft):
  return await journal.draft(call.graph, args.book, args.voucher, args.tx)


@expose(
  PatchDraft,
  VoucherRecord,
  "Update memo or append evidence, preserving entries.",
  writes=True,
)
async def patch_draft(call: AccountingCall, args: PatchDraft):
  return await journal.patch_draft(call.graph, args.book, args.tx, args.body)


@expose(
  ReviewDraft,
  VoucherRecord,
  "Hold, exclude or restore a draft with a recorded decision.",
  writes=True,
)
async def review_draft(call: AccountingCall, args: ReviewDraft):
  return await journal.review_draft(call.graph, args.book, args.tx, args.body)


@expose(
  VoucherKey, DeletedDraft, "Delete an unreviewed draft created in error.", writes=True
)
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


class NewPersonalBook(Input):
  name: Name


@expose(NewPersonalBook, BookRecord, "Open a personal CNY book", writes=True)
async def create_personal_book(call: AccountingCall, args: NewPersonalBook):
  await call.graph.lock("personal-book:" + args.name)
  existing = [
    book for book in await catalog.list_books(call.graph) if book["name"] == args.name
  ]
  if existing:
    if len(existing) != 1:
      raise FunctionError("More than one book has this name. Choose a book ID.")
    return existing[0]
  return await catalog.create_book(
    call.graph,
    Book(
      name=args.name,
      entity=args.name,
      base_currency=Commodity(code="CNY"),
      template="personal-cn",
    ),
  )


@expose(
  bills.ImportBill, Data, "Validate and import one bill file or attachment", writes=True
)
async def bill_import(call: AccountingCall, args: bills.ImportBill):
  return await bills.import_bill(
    call.graph, args, bills.BillFiles(pages=call.context.state.get("core.pdf"))
  )


@expose(
  bills.ImportBill, BillInspection, "Inspect one bill file without importing any rows"
)
async def bill_inspect(call: AccountingCall, args: bills.ImportBill):
  return await bills.inspect_bill(
    call.graph, args, bills.BillFiles(pages=call.context.state.get("core.pdf"))
  )


@expose(
  bills.Coverage, BillCoverage, "Find imported bank statement periods and gaps by account"
)
async def bill_coverage(call: AccountingCall, args: bills.Coverage):
  return await bills.bill_coverage(call.graph, args)


@expose(
  bills.PaymentMethods, Data, "Save payment method to funding account mappings", writes=True
)
async def bill_map(call: AccountingCall, args: bills.PaymentMethods):
  return await bills.save_methods(call.graph, args)


@expose(bills.Preview, Data, "Preview reconciled bill rows and draft proposals")
async def bill_preview(call: AccountingCall, args: bills.Preview):
  return await bills.preview(call.graph, args)


@expose(bills.Generate, Data, "Apply a reviewed bill preview", writes=True)
async def bill_generate(call: AccountingCall, args: bills.Generate):
  return await bills.generate(call.graph, args)


@expose(
  bills.PostBills,
  Data,
  "Post up to 500 reviewed bill drafts by date or voucher IDs",
  writes=True,
)
async def bill_post(call: AccountingCall, args: bills.PostBills):
  return await bills.post_bills(call.graph, args)


PROGRAM = ExtensionProgram(
  "Bookkeeping, open items, financial statements and report exports.",
  'The last expression is the script result. Use strings for amounts ("12.34", "1/3") '
  "and YYYY-MM-DD for dates. Use REST for general book setup, account or report "
  "definition changes, reopening periods and GnuCash import.\n\n"
  "Every ID is a Block ID. Search vouchers by memo or reference with `query` and "
  '`features=["lexical"]`. Open one with `read_blocks` for its entries, evidence and '
  "reversals. New vouchers reach the search index later.\n\n"
  "For imported bills use accounting_bill_preview with book and optional start/end "
  "(UTC+8), rows (bill Block IDs), and status: unposted, pending, ready, draft, "
  "held, excluded, posted, ignored, link, inferred, suspected or all. "
  "The default summary includes a review token "
  "for the full filtered range. Group by party, name, kind or source. "
  "Set detail=True and use offset and limit to inspect exceptions and proposals.",
  tuple(_functions),
  write_guide="""\
Use run_extension_action to look up accounts and create a draft. Set the book ID, date
and account codes for your entry. The example uses Small Enterprise CN accounts.
Set `reference` when the source has a number. A book rejects a reference in use
until its voucher is reversed or its draft deleted, and returns the existing voucher ID.
When an earlier result is unclear, page through `accounting_vouchers` for that date, with
no state filter, before creating it again. Use bill reconciliation for statement evidence.
Set `evidence` to the Block IDs of the source email, bill or file.
Use accounting_patch_draft to append evidence or edit the memo. For a reviewed draft,
use accounting_review_draft with state held (pending), excluded (outside this book)
or draft (resume), reason and actor. Held/excluded drafts retain their evidence and
cannot be posted. Delete only a draft created in error.
Tag receivable and payable lines with `"dimensions": {"party": party_id}` to track balances.
Query accounting_party_balances for assigned and unassigned amounts.
accounting_open_items requires accounts with settlement enabled.

For bills, find the attachment with query/read_blocks or use its Core file ID.
For ZIP, use help("core"). If a password is needed, ask the user to provide it in the
conversation and pass it in the action's password field.
Choose a CNY book with accounting_books or create one with accounting_create_personal_book.
Call accounting_bill_import once per file using {"book": book, "file": block_id}.
Supports CCB personal XLS, CCB corporate TXT and Bank of China personal debit PDF.
For encrypted PDFs use run_extension_action with the tool-level password, first call
core_open_pdf({"file": block_id}) then inspect or import the same file in that script.
Use accounting_bill_inspect before import to verify the file's own query dates, first and
last transaction dates and any declared balance. Supply expected_start/expected_end
when comparing dates stated in the email. An empty corporate export requires bank_account
on import because the file does not identify the account; its balances remain unknown.
Use accounting_bill_coverage with book, start, end and optional bank_account
to review imported statement coverage and uncovered dates.
Use accounting_accounts and accounting_bill_map to map exact payment methods to accounts.
Preview the range with rules (first match wins; source/kind/party_contains/title_contains),
overrides (row ID to category account, highest priority), default_expense, default_income
and fee_account. Use detail=True and status pending, inferred or suspected to inspect
exceptions. Check differences against existing vouchers. Correct their drafts, or reverse
and regenerate posted vouchers when their entries are wrong.
For the same transaction use matches (bank row ID to corresponding bill row ID or list
of bill row IDs). For split payments, multiple bank row IDs may point to the same bill row.
Amounts must balance, and differing transaction dates are flagged in preview.
Use independent to request a standalone entry and funding_accounts (row ID to funding
account) when the original method was unavailable. If preview lists duplicates, confirm
the reviewed pairs with separate_from (row ID to a list of distinct row IDs).
Use resolutions with source/kind/party_contains/title_contains and decision independent
or ignore for bulk decisions. Use transfer_accounts for the other funding account on an
unresolved transfer. For mixed payments use matches with the actual bank debit and map
the Alipay balance account.
After user review, pass the same summary arguments and token to accounting_bill_generate.
Each call processes up to 300 groups. Use next_token with the same arguments to continue.
Generate drafts by default. With explicit approval to post the reviewed drafts, pass
post=True to generate and post together. Alternatively, post saved drafts with
accounting_bill_post by start/end or voucher IDs, up to 500 at a time. Use status="all"
to include evidence links and ignored decisions alongside ready entries.
Trace with read_blocks and expand_entities: bill row → bill_file → core.zip.member → ZIP
→ incoming mail content.


```python
book = 1
ids = {a["code"]: a["id"] for a in accounting_accounts({"book": book})}
accounting_create_draft({"book": book, "voucher": {"date": "2026-12-10", "lines": [
  {"account_id": ids["1002"], "side": "debit", "value": "1.00"},
  {"account_id": ids["5001"], "side": "credit", "value": "1.00"},
]}})
```""",
)


def for_books(allowed: frozenset[int]) -> ExtensionProgram:
  """Only book-owned operations. Scope cannot be supplied by a program."""
  return ExtensionProgram(
    "Accounting for the books granted to this Sink.",
    "Use accounting_books({}) for the available books, accounting_accounts for "
    "account IDs and accounting_vouchers then accounting_voucher for entries and "
    "evidence IDs. Existing references do not grant access to their targets. "
    "General search, graph navigation, direct Block reads, opening books and "
    "importing files are unavailable. Use strings for amounts and YYYY-MM-DD for dates.",
    tuple(bind(allowed) for bind in _scoped),
    write_guide=(
      "Use run_extension_action to write. For a draft choose accounts in this book. "
      "Evidence and dimensions must belong to the same book. Use accounting_parties "
      "for the party dimension. Review debit and credit lines before posting. "
      "Use accounting_reverse to correct posted entries."
    ),
  )
