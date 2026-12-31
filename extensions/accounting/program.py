"""Accounting's typed Python interface over the REST service's business operations."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date
import json
from types import UnionType
from typing import Literal, TypeAliasType

from pydantic import Field, TypeAdapter

from app.business.extension_program.contract import (
  ExtensionProgram,
  Function,
  FunctionError,
  ProgramContext,
)

from . import bills, catalog, journal, ledger, reports, settlements
from .domain import (
  ID,
  Action,
  FinancialExpenseClassification,
  Book,
  BookKey,
  Commodity,
  DateWindow as DateWindow,
  DraftPatch,
  DraftReview,
  DraftBatch,
  Input,
  LedgerQuery,
  Name,
  Page,
  Party,
  Post,
  Problem,
  Reverse,
  Settlement,
  Transfer,
  Voucher,
  VoucherQuery,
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


class BalanceQuery(DateWindow):
  quantity: bool = False
  include_drafts: bool = False
  opening_trial: OpeningTrial | None = None


class ValidateDrafts(BookKey, DraftBatch):
  pass


class PartyBalanceQuery(BookKey):
  end: date | None = None
  account: ID | None = None
  party: ID | None = None
  include_drafts: bool = False


class VoucherKey(BookKey):
  tx: ID


class PendingQuery(BookKey, Page):
  pass


class PeriodKey(BookKey):
  period: str


class ReportKey(PeriodKey):
  definition: ID


class ReportPreview(ReportKey):
  include_drafts: bool = False
  opening_trial: OpeningTrial | None = None
  prior_year: PriorYearComparison | None = None


class ReportQuery(ReportPreview):
  trace: bool = False


class DefinitionsQuery(BookKey):
  detail: bool = False


class IssueReport(ReportKey):
  previous: ID | None = None


class IssuedKey(BookKey):
  report: ID


class IssuedQuery(IssuedKey):
  trace: bool = False


ExportFormat = Literal["xlsx", "csv"]


class ExportQuery(ReportPreview):
  format: ExportFormat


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


class ProgramGraph(Graph):
  """Share book admission and transaction locks across one script."""

  def __init__(self, context: ProgramContext, allowed: frozenset[int] | None) -> None:
    super().__init__(context.graph, restrict_references=allowed is not None)
    self.allowed = allowed
    self.publish_download = context.publish_download
    self.books: set[int] = set()
    self.locked: set[int] = set()

  async def prepare_book(self, book: int, *, writes: bool) -> None:
    if self.allowed is not None and book not in self.allowed:
      raise FunctionError("Book not available to this Sink")
    if writes and book not in self.locked:
      await self.lock_book(book)
      self.locked.add(book)
    if book not in self.books:
      await self.block(book, "book")
      self.books.add(book)


class NewPersonalBook(Input):
  name: Name


def _operations(allowed: frozenset[int] | None, *, writes: bool):
  def bind[T: Input](
    name: str,
    model: type[T],
    result: type[object] | TypeAliasType | UnionType,
    handler: Callable[[ProgramGraph, T], Awaitable[object]],
    description: str = "",
  ) -> Function[T]:
    async def invoke(context: ProgramContext, args: T) -> object:
      graph: ProgramGraph | None = context.state.get("accounting")
      if graph is None:
        graph = context.state["accounting"] = ProgramGraph(context, allowed)
      try:
        if isinstance(args, BookKey):
          await graph.prepare_book(args.book, writes=writes)
        return await handler(graph, args)
      except Problem as error:
        if allowed is not None and error.status == 404:
          raise FunctionError("Object not found in this book") from error
        raise FunctionError(json.dumps(error.issues, ensure_ascii=False)) from error

    return Function(name, description, model, TypeAdapter(result), invoke, writes)

  return bind


async def books(graph: ProgramGraph, _: Input):
  if graph.allowed is None:
    return await catalog.list_books(graph)
  return [
    catalog.book_view(node)
    for node in (await graph.nodes(graph.allowed)).values()
    if node.block.resolver == resolver("book")
  ]


async def balances(graph: ProgramGraph, args: BalanceQuery):
  start, end = args.window()
  return await ledger.trial_balance(
    graph,
    args.book,
    start,
    end,
    quantity=args.quantity,
    include_drafts=args.include_drafts,
    opening_trial=args.opening_trial,
  )


async def report_preview(graph: ProgramGraph, args: ReportPreview):
  return await reports.preview(
    graph,
    args.book,
    args.definition,
    args.period,
    trace=isinstance(args, ReportQuery) and args.trace,
    include_drafts=args.include_drafts,
    opening_trial=args.opening_trial,
    prior_year=args.prior_year,
  )


async def export(graph: ProgramGraph, args: ExportQuery):
  report = await report_preview(graph, args)
  return await download(graph, report, args.format)


async def download(graph: ProgramGraph, report: Data, format_: ExportFormat):
  file = await asyncio.to_thread(export_report, report, format_)
  failed = [check for check in report["checks"] if not check["ok"]]
  return {
    "url": await graph.publish_download(file.body, file.media_type, file.name),
    "reconciliation_ok": not failed,
    "failed_checks": failed,
    **{
      key: report[key]
      for key in (
        "can_issue",
        "issue_blockers",
        "scope",
        "comparison_scope",
        "comparison_basis",
        "prior_year",
      )
      if key in report
    },
  }


async def issued_report(graph: ProgramGraph, args: IssuedQuery):
  report = await reports.issued_report(graph, args.book, args.report)
  if not args.trace:
    report.pop("trace", None)
    report.pop("comparison_trace", None)
  return report


async def export_issued_report(graph: ProgramGraph, args: IssuedExport):
  report = await reports.issued_report(graph, args.book, args.report)
  return await download(graph, report, args.format)


async def profit_transfer(graph: ProgramGraph, args: ProfitTransfer):
  draft = await journal.profit_transfer(graph, args.book, args.body, args.period)
  return draft if draft["lines"] else None


async def issue_report(graph: ProgramGraph, args: IssueReport):
  report = await reports.issue_report(
    graph, args.book, args.definition, args.period, previous=args.previous
  )
  return reports.issue_receipt(report)


async def create_personal_book(graph: ProgramGraph, args: NewPersonalBook):
  await graph.lock("personal-book:" + args.name)
  existing = [book for book in await catalog.list_books(graph) if book["name"] == args.name]
  if existing:
    if len(existing) != 1:
      raise FunctionError("More than one book has this name. Choose a book ID.")
    return existing[0]
  return await catalog.create_book(
    graph,
    Book(
      name=args.name,
      entity=args.name,
      base_currency=Commodity(code="CNY"),
      template="personal-cn",
    ),
  )


def _functions(allowed: frozenset[int] | None) -> tuple[Function, ...]:
  read = _operations(allowed, writes=False)
  write = _operations(allowed, writes=True)
  # Only unrestricted access can create books or import arbitrary files.
  unrestricted = (
    ()
    if allowed is not None
    else (
      write(
        "create_personal_book",
        NewPersonalBook,
        BookRecord,
        create_personal_book,
        "Open a personal CNY book",
      ),
      read(
        "bill_inspect",
        bills.ImportBill,
        BillInspection,
        bills.inspect_bill,
        "Inspect one bill file without importing any rows",
      ),
      write(
        "bill_import",
        bills.ImportBill,
        Data,
        bills.import_bill,
        "Validate and import one bill file or attachment",
      ),
    )
  )
  return (
    read(
      "books",
      Input,
      list[BookRecord],
      books,
      "Pass {}.",
    ),
    read(
      "accounts",
      BookKey,
      list[AccountRecord],
      lambda graph, args: catalog.list_accounts(graph, args.book),
      "Use postable accounts in voucher lines.",
    ),
    read(
      "parties",
      BookKey,
      list[NamedRecord],
      lambda graph, args: catalog.list_parties(graph, args.book),
    ),
    read("vouchers", VoucherQuery, Vouchers, ledger.search_vouchers),
    read(
      "voucher",
      VoucherKey,
      VoucherRecord,
      lambda graph, args: journal.transaction(graph, args.book, args.tx),
    ),
    read(
      "validate_drafts",
      ValidateDrafts,
      list[DraftValidation],
      lambda graph, args: journal.validate_drafts(graph, args.book, args.transactions),
      "Check drafts for errors and settlement warnings before posting.",
    ),
    read(
      "balances",
      BalanceQuery,
      TrialBalance,
      balances,
      "Use include_drafts=True for a non-posting trial with draft differences and "
      "exclusions. Unposted transfers are excluded. Supply opening_trial for a sourced, "
      "balanced opening on or before "
      "start. Inspect fiscal_opening_basis and first_posted_date for first-year "
      "coverage.",
    ),
    read(
      "party_balances",
      PartyBalanceQuery,
      PartyBalances,
      lambda graph, args: ledger.party_balances(
        graph,
        args.book,
        args.end.isoformat() if args.end else None,
        account=args.account,
        party=args.party,
        include_drafts=args.include_drafts,
      ),
      "Debit minus credit by party, including unassigned balances and accounts without "
      "settlement. Use include_drafts=True for a trial.",
    ),
    read("detail_ledger", LedgerQuery, DetailPage, ledger.detail),
    read(
      "report_definitions",
      DefinitionsQuery,
      list[ReportDefinition],
      lambda graph, args: catalog.definitions(graph, args.book, detail=args.detail),
      "List report definitions. Use detail=True for their row rules.",
    ),
    read(
      "report",
      ReportQuery,
      Report,
      report_preview,
      "YYYY-MM, fiscal YYYY-Q1 to Q4, or YYYY. Check scope and issue_blockers. "
      "include_drafts=True excludes unposted transfers and prevents issuance. "
      "Supply opening_trial with"
      " full signed opening balances at the fiscal year start. For annual flow or "
      "fiscal opening statements prior_year can supply all archive rows. Check "
      "comparison_basis; missing_recorded_activity means the comparison is unknown.",
    ),
    read(
      "period_status",
      PeriodKey,
      PeriodStatus,
      lambda graph, args: journal.period_status(graph, args.book, args.period),
      "YYYY-MM. Closing also locks prior months.",
    ),
    read(
      "open_items",
      PendingQuery,
      PendingPage,
      lambda graph, args: settlements.pending_items(
        graph, args.book, offset=args.offset, limit=args.limit
      ),
      "Postings with unsettled amounts.",
    ),
    read("export", ExportQuery, Download, export, "Report period. 15-minute link."),
    read(
      "issued_reports",
      PeriodKey,
      list[IssueReceipt],
      lambda graph, args: reports.issued_reports(graph, args.book, args.period),
      "Recover saved report IDs by period, newest first.",
    ),
    read(
      "issued_report",
      IssuedQuery,
      IssuedReport,
      issued_report,
      "Read a saved report by ID. Use trace=True for entries.",
    ),
    read(
      "export_issued_report",
      IssuedExport,
      Download,
      export_issued_report,
      "Export the saved figures. Link valid for 15 minutes.",
    ),
    write(
      "profit_transfer",
      ProfitTransfer,
      VoucherRecord | None,
      profit_transfer,
      "YYYY-MM and a postable equity account. Review the cumulative transfer draft before "
      "accounting_post. None if no balance. Unposted transfers never enter draft trials.",
    ),
    write(
      "close_period",
      ClosePeriod,
      PeriodStatus,
      lambda graph, args: journal.change_period(
        graph, args.book, args.body, args.period, close=True
      ),
      "After approval, close through YYYY-MM. Check accounting_period_status "
      "before retrying.",
    ),
    write(
      "issue_report",
      IssueReport,
      IssueReceipt,
      issue_report,
      "Check accounting_report first. Only for deliberate reissue set previous to the "
      "latest saved ID for this definition and period.",
    ),
    write(
      "create_party",
      NewParty,
      NamedRecord,
      lambda graph, args: catalog.add_party(graph, args.book, args.party),
      "Returns the existing party with this name, if any.",
    ),
    write(
      "create_draft",
      NewDraft,
      VoucherRecord,
      lambda graph, args: journal.draft(graph, args.book, args.voucher),
    ),
    write(
      "edit_draft",
      EditDraft,
      VoucherRecord,
      lambda graph, args: journal.draft(graph, args.book, args.voucher, args.tx),
      "Replaces the draft. Keeps an omitted reference.",
    ),
    write(
      "patch_draft",
      PatchDraft,
      VoucherRecord,
      lambda graph, args: journal.patch_draft(graph, args.book, args.body, args.tx),
      "Update memo or append evidence, preserving entries.",
    ),
    write(
      "review_draft",
      ReviewDraft,
      VoucherRecord,
      lambda graph, args: journal.review_draft(graph, args.book, args.body, args.tx),
      "Hold, exclude or restore a draft with a recorded decision.",
    ),
    write(
      "classify_financial_expense",
      FinancialExpenseChange,
      Data,
      lambda graph, args: journal.classify_financial_expense(
        graph, args.book, args.body, args.tx, args.posting
      ),
      "Classify a posted expense posting as interest or other, or clear its "
      "classification. Requires review of source evidence.",
    ),
    write(
      "delete_draft",
      VoucherKey,
      DeletedDraft,
      lambda graph, args: journal.delete_draft(graph, args.book, args.tx),
    ),
    write(
      "post",
      PostVoucher,
      VoucherRecord,
      lambda graph, args: journal.post(graph, args.book, args.tx, args.body.actor),
      "Show debit and credit lines to the user before posting.",
    ),
    write(
      "reverse",
      ReverseVoucher,
      VoucherRecord,
      lambda graph, args: journal.reverse(graph, args.book, args.body, args.tx),
      "Use to correct a posted voucher.",
    ),
    write(
      "settle",
      Settle,
      SettlementRecord,
      lambda graph, args: settlements.add_settlement(graph, args.book, args.body),
      "Match opposing open items for the same account and party.",
    ),
    write(
      "revoke_settlement",
      RevokeSettlement,
      SettlementRecord,
      lambda graph, args: settlements.revoke(graph, args.book, args.body, args.settlement),
    ),
    *unrestricted,
    read(
      "bill_coverage",
      bills.Coverage,
      BillCoverage,
      bills.bill_coverage,
      "Find imported bank statement periods and gaps by account",
    ),
    write(
      "bill_map",
      bills.PaymentMethods,
      Data,
      bills.save_methods,
      "Save payment method to funding account mappings",
    ),
    read(
      "bill_preview",
      bills.Preview,
      Data,
      bills.preview,
      "Preview reconciled bill rows and draft proposals",
    ),
    write(
      "bill_generate", bills.Generate, Data, bills.generate, "Apply a reviewed bill preview"
    ),
    write(
      "bill_post",
      bills.PostBills,
      Data,
      bills.post_bills,
      "Post up to 500 reviewed bill drafts by date or voucher IDs",
    ),
  )


PROGRAM = ExtensionProgram(
  "Bookkeeping, open items, financial statements and report exports.",
  'The last expression is the script result. Use strings for amounts ("12.34", "1/3") '
  "and YYYY-MM-DD for dates. Use REST for general book setup, account or report "
  "definition changes and reopening periods.\n\n"
  "Every ID is a Block ID. Search vouchers by memo or reference with `query` and "
  '`features=["lexical"]`. Open one with `read_blocks` for its entries, evidence and '
  "reversals. New vouchers reach the search index later.\n\n"
  "For imported bills use accounting_bill_preview with book and optional start/end "
  "(UTC+8), rows (bill Block IDs), and status: unposted, pending, ready, draft, "
  "held, excluded, posted, ignored, link, inferred, suspected or all. "
  "The default summary includes a review token "
  "for the full filtered range. Group by party, name, kind or source. "
  "Set detail=True and use offset and limit to inspect exceptions and proposals.",
  _functions(None),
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
Supported bank exports include CCB personal current account XLS and CCB corporate TXT.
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
Each call applies decisions only to the matching groups it processes (up to 300).
Use next_token with the same arguments to continue. Detail mode applies only the page.
Later evidence links leave the existing voucher memo unchanged.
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
    "evidence IDs. To check later merchant details, use accounting_bill_preview "
    'with this book, rows set to the evidence IDs, detail=True and status="all". '
    "Existing references do not grant access to their targets. "
    "General search, graph navigation, direct Block reads, opening books and "
    "importing files are unavailable. Use strings for amounts and YYYY-MM-DD for dates.",
    _functions(allowed),
    write_guide=(
      "Use run_extension_action to write. For a draft choose accounts in this book. "
      "Evidence and dimensions must belong to the same book. Use accounting_parties "
      "for the party dimension. Review debit and credit lines before posting. "
      "Use accounting_reverse to correct posted entries."
    ),
  )
