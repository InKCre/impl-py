"""Peer-authenticated HTTP resources for accounting."""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Header, Query, Request, Response
from pydantic import Field, SecretStr
from starlette.background import BackgroundTask
from fastapi.responses import JSONResponse

from inkcre_core.business.job import JobManager
from inkcre_core.persistence.info_base.uow import graph_uow

from . import bills, catalog, gnucash, import_jobs, journal, ledger, reports, settlements
from .domain import (
  Account,
  AccountPatch,
  Action,
  Book,
  BookSettings,
  CashClassification,
  FinancialExpenseClassification,
  Commodity,
  DraftBatch,
  Definition,
  DraftPatch,
  DraftReview,
  Evidence,
  Input,
  Party,
  Post,
  Problem,
  Reconciliation,
  Reverse,
  Settlement,
  Transfer,
  Voucher,
  VoucherState,
  fail,
)
from .export import export_report
from .gnucash_xml import MAX_UPLOAD
from .graph import Data, Graph, content, resolver, view
from .records import (
  BillCoverage,
  BillGenerateResult,
  BillImportReceipt,
  BillInspection,
  BillMethodMappings,
  BillPostResult,
  BillPreviewResult,
  DraftValidation,
  PeriodStatus,
  VoucherRecord,
)

api = APIRouter()
Key = Annotated[str | None, Header(alias="Idempotency-Key", max_length=200, min_length=1)]
ID = Annotated[int, Field(gt=0, le=2147483647)]
Format = Literal["json", "csv", "xlsx"]
type Operation = Callable[[Graph], Awaitable[Data]]


def failure(error: Problem):
  return JSONResponse(status_code=error.status, content={"issues": error.issues})


async def mutate(  # noqa: PLR0913
  operation: Operation,
  *,
  scope: str,
  key: str | None,
  args=None,
  book: int | None = None,
  lock: str | None = None,
  admit_jobs: bool = False,
):
  identity = gnucash.fingerprint({"scope": scope, "key": key}) if key is not None else None
  digest = gnucash.fingerprint({"args": args}) if identity is not None else None
  try:
    async with graph_uow(admit_jobs=admit_jobs) as uow:
      graph = Graph(uow)
      if book is not None:
        await graph.lock_book(book)
        await graph.block(book, "book")
      if lock is not None:
        await graph.lock(lock)
      if identity is not None:
        # A book-scoped receipt is already serialized by its book lock.
        if book is None:
          await graph.lock("request:" + identity)
        rows = await uow.blocks.find_json_field_many(
          (resolver("request"),), "identity", (identity,)
        )
        if rows:
          receipt = content(rows[0])
          if receipt["digest"] != digest:
            fail("Idempotency-Key", "key was already used with different input", 409)
          return receipt["response"]
      response = await operation(graph)
      if identity is not None:
        await graph.add(
          "request", {"identity": identity, "digest": digest, "response": response}, book
        )
      return response
  except Problem as error:
    return failure(error)


async def read[T](
  operation: Callable[[Graph], Awaitable[T]],
  *,
  book: int | None = None,
  admit_jobs: bool = False,
):
  try:
    async with graph_uow(repeatable_read=True, admit_jobs=admit_jobs) as uow:
      graph = Graph(uow)
      if book is not None:
        await graph.block(book, "book")
      return await operation(graph)
  except Problem as error:
    return failure(error)


def change(
  operation: Operation, book: int, scope: str, key: str | None, body: Input | None = None
):
  return mutate(
    operation,
    book=book,
    scope=f"books/{book}/{scope}",
    key=key,
    args=body.model_dump(mode="json", exclude_unset=True) if body is not None else None,
  )


def scoped_bill[T: bills.BillBook](model: type[T], book: int, body: Input) -> T:
  return model.model_validate({"book": book, **body.model_dump(mode="json")})


@api.get("/templates")
async def list_templates():
  return [
    {
      "key": key,
      **{field: data.get(field) for field in ("name", "version", "sources")},
      "accounts": len(data["accounts"]),
      "definitions": [item["key"] for item in data["definitions"]],
    }
    for key, data in sorted(catalog.templates().items())
  ]


@api.post("/books")
async def create_book(body: Book, key: Key = None):
  return await mutate(
    lambda graph: catalog.create_book(graph, body),
    scope="books",
    key=key,
    args=body.model_dump(mode="json"),
  )


@api.get("/books")
async def books():
  return await read(catalog.list_books)


@api.get("/books/{book}")
async def book_details(book: ID):
  return await read(lambda graph: catalog.get_book(graph, book), book=book)


@api.patch("/books/{book}")
async def update_book(book: ID, body: BookSettings, key: Key = None):
  return await change(
    lambda graph: catalog.change_book(graph, book, body), book, "settings", key, body
  )


@api.post("/books/{book}/templates/{template}")
async def install(book: ID, template: str, definitions_only: bool = True, key: Key = None):
  return await mutate(
    lambda graph: catalog.install_template(
      graph, book, template, definitions_only=definitions_only
    ),
    book=book,
    scope=f"books/{book}/templates/{template}",
    key=key,
    args=definitions_only,
  )


@api.get("/books/{book}/commodities")
async def commodities(book: ID):
  async def list_(graph):
    return [view(row) for row in await graph.children(book, "commodity")]

  return await read(list_, book=book)


@api.post("/books/{book}/commodities")
async def add_commodity(book: ID, body: Commodity, key: Key = None):
  return await change(
    lambda graph: catalog.add_commodity(graph, book, body), book, "commodities", key, body
  )


@api.get("/books/{book}/parties")
async def parties(book: ID):
  return await read(lambda graph: catalog.list_parties(graph, book), book=book)


@api.post("/books/{book}/parties")
async def add_party(book: ID, body: Party, key: Key = None):
  return await change(
    lambda graph: catalog.add_party(graph, book, body), book, "parties", key, body
  )


@api.get("/books/{book}/accounts")
async def account_list(book: ID, tree: bool = True):
  operation = catalog.account_tree if tree else catalog.list_accounts
  return await read(lambda graph: operation(graph, book), book=book)


@api.post("/books/{book}/accounts")
async def new_account(book: ID, body: Account, key: Key = None):
  return await change(
    lambda graph: catalog.add_account(graph, book, body), book, "accounts", key, body
  )


@api.patch("/books/{book}/accounts/{account}")
async def update_account(book: ID, account: ID, body: AccountPatch, key: Key = None):
  return await change(
    lambda graph: catalog.patch_account(graph, book, account, body),
    book,
    f"accounts/{account}",
    key,
    body,
  )


FilePassword = Annotated[SecretStr | None, Header(alias="X-File-Password")]


@api.post("/books/{book}/bills/import", response_model=BillImportReceipt)
async def import_bill_file(
  book: ID, body: bills.ImportBillBody, key: Key = None, password: FilePassword = None
):
  request = scoped_bill(bills.ImportBill, book, body)
  return await change(
    lambda graph: bills.import_bill(graph, request, bills.BillFiles(password=password)),
    book,
    "bills/import",
    key,
    request,
  )


@api.post("/books/{book}/bills/inspect", response_model=BillInspection)
async def inspect_bill_file(
  book: ID, body: bills.ImportBillBody, password: FilePassword = None
):
  request = scoped_bill(bills.ImportBill, book, body)
  return await read(
    lambda graph: bills.inspect_bill(graph, request, bills.BillFiles(password=password)),
    book=book,
  )


@api.post("/books/{book}/bills/coverage", response_model=BillCoverage)
async def bill_coverage(book: ID, body: bills.CoverageBody):
  request = scoped_bill(bills.Coverage, book, body)
  return await read(lambda graph: bills.bill_coverage(graph, request), book=book)


@api.patch("/books/{book}/bills/payment-methods", response_model=BillMethodMappings)
async def save_bill_methods(book: ID, body: bills.PaymentMethodsBody, key: Key = None):
  request = scoped_bill(bills.PaymentMethods, book, body)
  return await change(
    lambda graph: bills.save_methods(graph, request),
    book,
    "bills/payment-methods",
    key,
    request,
  )


@api.post("/books/{book}/bills/preview", response_model=BillPreviewResult)
async def preview_bills(book: ID, body: bills.PreviewBody):
  request = scoped_bill(bills.Preview, book, body)
  return await read(lambda graph: bills.preview(graph, request), book=book)


@api.post(
  "/books/{book}/bills/generate",
  response_model=BillGenerateResult,
  response_model_exclude_unset=True,
)
async def generate_bills(book: ID, body: bills.GenerateBody, key: Key = None):
  request = scoped_bill(bills.Generate, book, body)
  return await change(
    lambda graph: bills.generate(graph, request), book, "bills/generate", key, request
  )


@api.post(
  "/books/{book}/bills/post",
  response_model=BillPostResult,
  response_model_exclude_unset=True,
)
async def post_bill_drafts(book: ID, body: bills.PostBillsBody, key: Key = None):
  request = scoped_bill(bills.PostBills, book, body)
  return await change(
    lambda graph: bills.post_bills(graph, request), book, "bills/post", key, request
  )


@api.get("/books/{book}/transactions")
async def transactions(  # noqa: PLR0913
  book: ID,
  start: date | None = None,
  end: date | None = None,
  state: VoucherState | None = None,
  offset: int = Query(0, ge=0),
  limit: int = Query(100, ge=1, le=1000),
):
  async def list_(graph):
    first, last = ledger.date_strings(start, end)
    return await ledger.search_vouchers(
      graph, book, state=state, start=first, end=last, offset=offset, limit=limit
    )

  return await read(list_, book=book)


@api.post("/books/{book}/transactions", response_model=VoucherRecord)
async def new_transaction(book: ID, body: Voucher, key: Key = None):
  return await change(
    lambda graph: journal.draft(graph, book, body), book, "transactions", key, body
  )


@api.get("/books/{book}/transactions/{tx}", response_model=VoucherRecord)
async def transaction(book: ID, tx: ID):
  return await read(lambda graph: journal.transaction(graph, book, tx), book=book)


@api.put("/books/{book}/transactions/{tx}", response_model=VoucherRecord)
async def edit_transaction(book: ID, tx: ID, body: Voucher, key: Key = None):
  return await change(
    lambda graph: journal.draft(graph, book, body, tx),
    book,
    f"transactions/{tx}/edit",
    key,
    body,
  )


@api.patch("/books/{book}/transactions/{tx}", response_model=VoucherRecord)
async def patch_transaction(book: ID, tx: ID, body: DraftPatch, key: Key = None):
  return await change(
    lambda graph: journal.patch_draft(graph, book, tx, body),
    book,
    f"transactions/{tx}/patch",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/review", response_model=VoucherRecord)
async def review_transaction(book: ID, tx: ID, body: DraftReview, key: Key = None):
  return await change(
    lambda graph: journal.review_draft(graph, book, tx, body),
    book,
    f"transactions/{tx}/review",
    key,
    body,
  )


@api.delete("/books/{book}/transactions/{tx}")
async def delete_transaction(book: ID, tx: ID, key: Key = None):
  return await change(
    lambda graph: journal.delete_draft(graph, book, tx),
    book,
    f"transactions/{tx}/delete",
    key,
  )


@api.post("/books/{book}/transactions/validate", response_model=list[DraftValidation])
async def validate_transactions(book: ID, body: DraftBatch):
  return await read(
    lambda graph: journal.validate_drafts(graph, book, body.transactions), book=book
  )


@api.get("/books/{book}/transactions/{tx}/validation", response_model=DraftValidation)
async def validation(book: ID, tx: ID):
  async def validate(graph):
    return (await journal.validate_drafts(graph, book, [tx]))[0]

  return await read(validate, book=book)


@api.post("/books/{book}/transactions/{tx}/post", response_model=VoucherRecord)
async def post(book: ID, tx: ID, body: Post = Post(), key: Key = None):
  return await change(
    lambda graph: journal.post(graph, book, tx, body.actor),
    book,
    f"transactions/{tx}/post",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/reverse", response_model=VoucherRecord)
async def reverse(book: ID, tx: ID, body: Reverse, key: Key = None):
  return await change(
    lambda graph: journal.reverse(graph, book, tx, body),
    book,
    f"transactions/{tx}/reverse",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/postings/{posting}/reconciliation")
async def reconcile(book: ID, tx: ID, posting: ID, body: Reconciliation, key: Key = None):
  return await change(
    lambda graph: journal.reconcile(graph, book, tx, posting, body),
    book,
    f"transactions/{tx}/postings/{posting}/reconciliation",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/postings/{posting}/cash-flow")
async def classify_cash(
  book: ID, tx: ID, posting: ID, body: CashClassification, key: Key = None
):
  return await change(
    lambda graph: journal.classify_cash(graph, book, tx, posting, body),
    book,
    f"transactions/{tx}/postings/{posting}/cash-flow",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/postings/{posting}/financial-expense")
async def classify_financial_expense(
  book: ID, tx: ID, posting: ID, body: FinancialExpenseClassification, key: Key = None
):
  return await change(
    lambda graph: journal.classify_financial_expense(graph, book, tx, posting, body),
    book,
    f"transactions/{tx}/postings/{posting}/financial-expense",
    key,
    body,
  )


@api.post("/books/{book}/transactions/{tx}/evidence")
async def attach(book: ID, tx: ID, body: Evidence, key: Key = None):
  return await change(
    lambda graph: journal.attach_evidence(graph, book, tx, body.block_id, add=True),
    book,
    f"transactions/{tx}/evidence",
    key,
    body,
  )


@api.delete("/books/{book}/transactions/{tx}/evidence/{block}")
async def detach(book: ID, tx: ID, block: ID, key: Key = None):
  return await change(
    lambda graph: journal.attach_evidence(graph, book, tx, block, add=False),
    book,
    f"transactions/{tx}/evidence/{block}/delete",
    key,
  )


@api.get("/books/{book}/settlements")
async def settlement_list(book: ID):
  return await read(lambda graph: settlements.active_settlements(graph, book), book=book)


@api.post("/books/{book}/settlements")
async def settle(book: ID, body: Settlement, key: Key = None):
  return await change(
    lambda graph: settlements.add_settlement(graph, book, body),
    book,
    "settlements",
    key,
    body,
  )


@api.post("/books/{book}/settlements/{identity}/revoke")
async def revoke(book: ID, identity: ID, body: Action, key: Key = None):
  return await change(
    lambda graph: settlements.revoke(graph, book, identity, body),
    book,
    f"settlements/{identity}/revoke",
    key,
    body,
  )


@api.get("/books/{book}/periods/{period}", response_model=PeriodStatus)
async def period_status(book: ID, period: str):
  return await read(lambda graph: journal.period_status(graph, book, period), book=book)


@api.post("/books/{book}/periods/{period}/close")
async def close(book: ID, period: str, body: Action, key: Key = None):
  return await change(
    lambda graph: journal.change_period(graph, book, period, body, close=True),
    book,
    f"periods/{period}/close",
    key,
    body,
  )


@api.post("/books/{book}/periods/{period}/reopen")
async def reopen(book: ID, period: str, body: Action, key: Key = None):
  return await change(
    lambda graph: journal.change_period(graph, book, period, body, close=False),
    book,
    f"periods/{period}/reopen",
    key,
    body,
  )


@api.post("/books/{book}/periods/{period}/rebuild-summary")
async def rebuild_period_summary(book: ID, period: str, key: Key = None):
  return await change(
    lambda graph: journal.rebuild_summary(graph, book, period),
    book,
    f"periods/{period}/rebuild-summary",
    key,
  )


@api.post("/books/{book}/periods/{period}/profit-transfer")
async def transfer(book: ID, period: str, body: Transfer, key: Key = None):
  return await change(
    lambda graph: journal.profit_transfer(graph, book, period, body),
    book,
    f"periods/{period}/profit-transfer",
    key,
    body,
  )


@api.get("/books/{book}/ledgers/{kind}")
async def ledgers(  # noqa: PLR0913
  book: ID,
  kind: Literal[
    "trial-balance", "general", "detail", "journal", "open-items", "party-balances"
  ],
  start: date | None = None,
  end: date | None = None,
  account: ID | None = None,
  offset: int = Query(0, ge=0),
  limit: int = Query(100, ge=1, le=1000),
  quantity: bool = False,
  include_drafts: bool = False,
  party: ID | None = None,
):
  async def query(graph):
    first, last = ledger.date_strings(start, end)
    if include_drafts and kind not in {"trial-balance", "party-balances"}:
      fail(
        "include_drafts",
        "draft previews are available for trial-balance and party-balances",
      )
    if kind == "party-balances":
      if first is not None:
        fail("start", "party balances are as of the end date")
      return await ledger.party_balances(
        graph, book, last, account=account, party=party, include_drafts=include_drafts
      )
    if kind == "open-items":
      result = await ledger.receivables(graph, book, last)
      result["settlements"] = await settlements.active_settlements(graph, book)
      return result
    if kind == "trial-balance":
      return await ledger.trial_balance(
        graph, book, first, last, quantity=quantity, include_drafts=include_drafts
      )
    if kind == "general":
      return await ledger.general(graph, book, first, last, account)
    return await ledger.detail(
      graph,
      book,
      first,
      last,
      account=account,
      cash_only=kind == "journal",
      offset=offset,
      limit=limit,
    )

  return await read(query, book=book)


@api.get("/books/{book}/report-definitions")
async def definitions(book: ID, detail: bool = False):
  return await read(
    lambda graph: catalog.definitions(graph, book, detail=detail), book=book
  )


@api.post("/books/{book}/report-definitions")
async def new_definition(book: ID, body: Definition, key: Key = None):
  return await change(
    lambda graph: catalog.write_definition(graph, book, body),
    book,
    "report-definitions",
    key,
    body,
  )


@api.put("/books/{book}/report-definitions/{identity}")
async def edit_definition(book: ID, identity: ID, body: Definition, key: Key = None):
  return await change(
    lambda graph: catalog.write_definition(graph, book, body, identity),
    book,
    f"report-definitions/{identity}",
    key,
    body,
  )


def rendered(result: Data | JSONResponse, format_: Format):
  if format_ == "json" or not isinstance(result, dict):
    return result
  try:
    file = export_report(result, format_)
  except Problem as error:
    return failure(error)
  return Response(
    file.body,
    media_type=file.media_type,
    headers={
      "Content-Disposition": f"attachment; filename={file.name}",
      "X-Accounting-Reconciliation-Ok": str(
        all(item["ok"] for item in result["checks"])
      ).lower(),
      "X-Accounting-Basis": (result.get("scope") or {}).get("basis", "unknown"),
    },
  )


@api.get("/books/{book}/reports/{definition}")
async def report(  # noqa: PLR0913
  book: ID,
  definition: ID,
  period: str,
  format: Format = "json",
  trace: bool = False,
  include_drafts: bool = False,
):
  result = await read(
    lambda graph: reports.preview(
      graph, book, definition, period, trace=trace, include_drafts=include_drafts
    )
  )
  return rendered(result, format)


@api.post("/books/{book}/reports/{definition}/issue")
async def issue(
  book: ID, definition: ID, period: str, key: Key = None, include_drafts: bool = False
):
  if include_drafts:
    return failure(
      Problem(
        422, {"field": "include_drafts", "message": "draft previews cannot be issued"}
      )
    )
  return await change(
    lambda graph: reports.issue_report(graph, book, definition, period),
    book,
    f"reports/{definition}/{reports.canonical_period(period)}/issue",
    key,
  )


@api.get("/books/{book}/issued-reports/{identity}")
async def issued(book: ID, identity: ID, format: Format = "json"):
  result = await read(lambda graph: reports.issued_report(graph, book, identity), book=book)
  return rendered(result, format)


async def accepted_import(result: Data | JSONResponse):
  if isinstance(result, JSONResponse):
    return result
  if "status" not in result:
    # Idempotency receipts from synchronous imports still point to the same import.
    identity = result["id"]
    result = await read(lambda graph: import_jobs.current(graph, identity), admit_jobs=True)
    if isinstance(result, JSONResponse):
      return result
  return JSONResponse(
    status_code=202,
    content=result,
    headers={"Location": f"/accounting/imports/gnucash/{result['id']}", "Retry-After": "1"},
    background=BackgroundTask(JobManager.notify_worker),
  )


@api.post("/imports/gnucash", status_code=202)
async def preview_import(  # noqa: PLR0913
  request: Request,
  book_id: ID | None = None,
  name: str = "GnuCash",
  base_currency: str | None = None,
  retain_source: bool = True,
  key: Key = None,
):
  from hashlib import sha256

  from pydantic import ValidationError

  try:
    options = gnucash.ImportOptions(
      book_id=book_id, name=name, base_currency=base_currency, retain_source=retain_source
    )
  except ValidationError as error:
    return JSONResponse(
      status_code=422,
      content={"issues": error.errors(include_context=False, include_url=False)},
    )
  data = bytearray()
  async for chunk in request.stream():
    if len(data) + len(chunk) > MAX_UPLOAD:
      return JSONResponse(
        status_code=413,
        content={"issues": [{"field": "file", "message": "upload exceeds size limit"}]},
      )
    data.extend(chunk)
  raw = bytes(data)

  async def submit(graph: Graph):
    identity = await gnucash.stage_source(graph, raw, options)
    return await import_jobs.enqueue(graph, identity, phase="preview")

  return await accepted_import(
    await mutate(
      submit,
      scope="imports/gnucash",
      key=key,
      args={**options.model_dump(), "sha256": sha256(raw).hexdigest()},
      admit_jobs=True,
    )
  )


@api.get("/imports/gnucash/{identity}")
async def import_result(identity: ID):
  return await read(lambda graph: import_jobs.current(graph, identity), admit_jobs=True)


async def submit_import_attempt(
  identity: int, body: import_jobs.CommitOptions, key: str | None, *, retry: bool
):
  action = "retry" if retry else "commit"
  return await accepted_import(
    await mutate(
      lambda graph: import_jobs.enqueue(
        graph,
        identity,
        phase=None if retry else "commit",
        rates=body.rates if "rates" in body.model_fields_set else None,
        retry=retry,
      ),
      scope=f"imports/gnucash/{identity}/{action}",
      lock=f"import-request:{identity}",
      key=key,
      args=body.model_dump(exclude_unset=retry),
      admit_jobs=True,
    )
  )


@api.post("/imports/gnucash/{identity}/commit", status_code=202)
async def commit_import(
  identity: ID,
  body: import_jobs.CommitOptions = import_jobs.CommitOptions(),
  key: Key = None,
):
  return await submit_import_attempt(identity, body, key, retry=False)


@api.post("/imports/gnucash/{identity}/retry", status_code=202)
async def retry_import(
  identity: ID,
  body: import_jobs.CommitOptions = import_jobs.CommitOptions(),
  key: Key = None,
):
  return await submit_import_attempt(identity, body, key, retry=True)


@api.get("/imports/gnucash/{identity}/source")
async def download_source(identity: ID):
  async def fetch(graph):
    source = await gnucash.source_block(graph, identity)
    data = await gnucash.source_bytes(graph, source)
    compressed = data.startswith(b"\x1f\x8b")
    return Response(
      data,
      media_type="application/gzip" if compressed else "application/xml",
      headers={
        "Content-Disposition": 'attachment; filename="gnucash.xml'
        + (".gz" if compressed else "")
        + '"'
      },
    )

  return await read(fetch)
