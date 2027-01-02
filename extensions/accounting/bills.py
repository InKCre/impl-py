"""Import bill evidence and turn a reviewed reconciliation into draft vouchers."""

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import date
from fractions import Fraction
from decimal import Decimal
import hashlib
import re
from typing import Annotated, Literal, cast

from pydantic import Field, SecretStr, model_validator
from inkcre_core.libs.obsrv.telemetry import operation

from inkcre_core.business.info_base.files import FileError, read_file, resolve_file
from inkcre_core.schemas.info_base.block import BlockModel

from . import catalog, journal
from .boc import parse_boc
from .bill_formats import (
  BANKS,
  bank_for_method,
  BillError,
  BillRow,
  CARD,
  Statement,
  ZERO,
  parse_statement,
)
from .bill_matching import (
  BankPeriod,
  Group,
  Item,
  bank_accounts,
  flow,
  ignored,
  manual_groups,
  reconcile,
)
from .domain import ID, INACTIVE_DRAFT_STATES, Input, Name, Voucher, fail, period_for
from .graph import Data, Graph, batches, content, edge, encoded, resolver, row_id
from .monthly import accepts_postings

METHOD = "bill_method:"
FUNDING = "bill_funding:"
MATCH = "bill_match:"
DISTINCT = "bill_distinct:"
EXPECTED = "bill_expected_net"
ACTUAL = "bill_actual_net"
BILL_FIELDS = tuple(field.name for field in fields(BillRow))
PageStatus = Literal[
  "unposted",
  "all",
  "pending",
  "ready",
  "draft",
  "held",
  "excluded",
  "posted",
  "ignored",
  "link",
  "inferred",
  "suspected",
]


class BillBook(Input):
  book: ID


class ImportBillBody(Input):
  file: ID
  bank_account: Annotated[str, Field(pattern=r"^[0-9]{1,64}$")] | None = None
  expected_start: date | None = None
  expected_end: date | None = None

  @model_validator(mode="after")
  def validate_expected_period(self):
    if (
      self.expected_start and self.expected_end and self.expected_start > self.expected_end
    ):
      raise ValueError("Expected start date is after end date")
    return self


class ImportBill(BillBook, ImportBillBody):
  pass


class CoverageBody(Input):
  start: date
  end: date
  bank_account: Annotated[str, Field(pattern=r"^[0-9]{1,64}$")] | None = None

  @model_validator(mode="after")
  def require_order(self):
    if self.start > self.end:
      raise ValueError("Start date is after end date")
    return self


class Coverage(BillBook, CoverageBody):
  pass


class PaymentMethodsBody(Input):
  methods: Annotated[dict[Name, ID | None], Field(max_length=200)]


class PaymentMethods(BillBook, PaymentMethodsBody):
  pass


class Condition(Input):
  source: Literal["wechat", "alipay", "meituan", "ccb", "boc"] | None = None
  kind: Name | None = None
  party_contains: Name | None = None
  title_contains: Name | None = None
  from_date: date | None = None
  to_date: date | None = None

  @model_validator(mode="after")
  def require_condition(self):
    if not any(getattr(self, key) for key in Condition.model_fields):
      raise ValueError("Supply a source, kind, party or title condition")
    if self.from_date and self.to_date and self.from_date > self.to_date:
      raise ValueError("Start date is after end date")
    return self

  def matches(self, row: BillRow, detail: BillRow | None) -> bool:
    evidence = (row,) if detail is None else (row, detail)
    return (
      (self.source is None or self.source == row.source)
      and (self.from_date is None or self.from_date.isoformat() <= row.day)
      and (self.to_date is None or row.day <= self.to_date.isoformat())
      and (self.kind is None or any(self.kind == item.kind for item in evidence))
      and (
        self.party_contains is None
        or self.party_contains.casefold() in row.party.casefold()
      )
      and (
        self.title_contains is None
        or any(self.title_contains.casefold() in item.name.casefold() for item in evidence)
      )
    )


class Rule(Condition):
  account: ID


class ResolutionRule(Condition):
  decision: Literal["independent", "ignore"]
  funding_account: ID | None = None


class PreviewBody(Input):
  start: date | None = None
  end: date | None = None
  status: PageStatus = "unposted"
  detail: bool = False
  group_by: Literal["party", "name", "kind", "source"] = "party"
  rows: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  offset: Annotated[int, Field(ge=0)] = 0
  limit: Annotated[int, Field(ge=1, le=60)] = 30
  rules: Annotated[list[Rule], Field(max_length=100)] = Field(default_factory=list)
  overrides: Annotated[dict[int, ID], Field(max_length=200)] = Field(default_factory=dict)
  matches: Annotated[
    dict[int, ID | Annotated[list[ID], Field(min_length=1, max_length=200)]],
    Field(max_length=200),
  ] = Field(default_factory=dict)
  separate_from: Annotated[dict[int, list[ID]], Field(max_length=200)] = Field(
    default_factory=dict
  )
  independent: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  ignore: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  restore: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  funding_accounts: Annotated[dict[int, ID], Field(max_length=200)] = Field(
    default_factory=dict
  )
  resolutions: Annotated[list[ResolutionRule], Field(max_length=50)] = Field(
    default_factory=list
  )
  transfer_accounts: Annotated[dict[int, ID], Field(max_length=200)] = Field(
    default_factory=dict
  )
  default_expense: ID | None = None
  default_income: ID | None = None
  fee_account: ID | None = None


class Preview(BillBook, PreviewBody):
  pass


class GenerateBody(PreviewBody):
  token: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
  batch_size: Annotated[int, Field(ge=1, le=300)] = 300
  post: bool = False


class Generate(Preview, GenerateBody):
  pass


class PostBillsBody(Input):
  start: date | None = None
  end: date | None = None
  vouchers: Annotated[list[ID], Field(max_length=500)] = Field(default_factory=list)
  limit: Annotated[int, Field(ge=1, le=500)] = 300


class PostBills(BillBook, PostBillsBody):
  pass


def _match_pairs(body: PreviewBody) -> set[tuple[int, int]]:
  return {
    (bank, provider)
    for bank, value in body.matches.items()
    for provider in (value if isinstance(value, list) else [value])
  }


def _match_restore(pairs: set[tuple[int, int]], restore: set[int]) -> set[int]:
  restored = set(restore)
  # Restoring any constituent revokes the reviewed split/combined match as a whole.
  while (
    linked := {
      identity for pair in pairs if restored.intersection(pair) for identity in pair
    }
    - restored
  ):
    restored.update(linked)
  return restored


async def _bill_file(graph: Graph, identity: int) -> BlockModel:
  try:
    return await resolve_file(graph.uow, identity)
  except FileError as error:
    fail("file", str(error), file=identity)


@dataclass(frozen=True)
class BillFiles:
  """Request-only input. Credentials are never part of the bill or its receipt."""

  pages: dict[int, tuple[str, ...]] | None = field(default=None, repr=False)
  password: SecretStr | None = field(default=None, repr=False)

  async def parse(self, graph: Graph, block: BlockModel) -> Statement:
    pages = self.pages.get(row_id(block)) if self.pages else None
    if pages is None:
      raw = await read_file(graph.uow, block)
      if not raw.startswith(b"%PDF-"):
        with operation("bill.parse"):
          return await asyncio.to_thread(parse_statement, raw)
      # Older hosts still support the non-PDF formats.
      try:
        from inkcre_core.business.info_base.files import pdf_pages
      except ImportError:
        raise BillError("中行 PDF 需要支持 core_open_pdf 的 Core 版本") from None
      with operation("file.pdf"):
        pages = await asyncio.to_thread(pdf_pages, raw, self.password)
    with operation("bill.parse"):
      return await asyncio.to_thread(parse_boc, pages)


async def _parse_bill(
  graph: Graph, block: BlockModel, account: str | None, files: BillFiles
) -> Statement:
  try:
    statement = await files.parse(graph, block)
  except (FileError, BillError) as error:
    fail("file", str(error), file=row_id(block))
  if account and statement.source not in BANKS:
    fail("bank_account", "只可为银行账单指定银行账号")
  if account and statement.bank_account and statement.bank_account != account:
    fail("bank_account", "指定账号与账单明细账号不符")
  if account and not statement.bank_account:
    statement = replace(statement, bank_account=account, bank_account_source="provided")
  return statement


def _receipt(statement: Statement) -> Data:
  days = [row.day for row in statement.rows]
  return {
    "source": statement.source,
    "format": statement.format,
    "count": len(statement.rows),
    "bank_account": statement.bank_account,
    "bank_account_source": statement.bank_account_source,
    "start": statement.start,
    "end": statement.end,
    "first_transaction_date": min(days, default=None),
    "last_transaction_date": max(days, default=None),
    "opening_balance": statement.opening_balance,
    "closing_balance": statement.closing_balance,
    "methods": sorted(
      {
        method
        for row in statement.rows
        if not ignored(row)
        for method in (row.method, row.transfer)
        if method
      }
    ),
  }


def _receipt_defaults(receipt: Data) -> Data:
  return {
    "format": "ccb_personal_xls"
    if receipt["source"] == "ccb"
    else ("wechat_xlsx" if receipt["source"] == "wechat" else f"{receipt['source']}_csv"),
    "bank_account_source": "file" if receipt["bank_account"] else None,
    "first_transaction_date": None,
    "last_transaction_date": None,
    "opening_balance": None,
    "closing_balance": None,
    **receipt,
  }


def _period_warnings(receipt: Data, body: ImportBillBody) -> list[str]:
  return [
    f"文件{label} {receipt[field]} 与声明{label} {expected.isoformat()} 不一致"
    for field, label, expected in (
      ("start", "起始日期", body.expected_start),
      ("end", "结束日期", body.expected_end),
    )
    if expected and receipt[field] != expected.isoformat()
  ]


async def inspect_bill(
  graph: Graph, body: ImportBill, files: BillFiles = BillFiles()
) -> Data:
  block = await _bill_file(graph, body.file)
  receipt = _receipt(await _parse_bill(graph, block, body.bank_account, files))
  return {**receipt, "file": row_id(block), "warnings": _period_warnings(receipt, body)}


def _stored_row(data: Data) -> BillRow:
  return BillRow(**{key: data[key] for key in BILL_FIELDS if key in data})


def _bank_overlaps(
  statement: Statement, current: dict[str, BlockModel]
) -> dict[str, BlockModel]:
  """Pair only unique masked/unmasked personal rows with identical banking facts."""
  if statement.format != "ccb_personal_xls":
    return {}

  def unique(rows: list[BillRow]) -> dict[BillRow, BillRow | None]:
    index: dict[BillRow, BillRow | None] = {}
    for row in rows:
      # Personal statement numbers are derived from the note as well as the funds.
      key = replace(row, note="", number="")
      index[key] = None if key in index else row
    return index

  prior = unique(
    [
      _stored_row(data)
      for block in current.values()
      if (data := content(block))["source"] == "ccb"
      and data.get("bank_account") == statement.bank_account
      and not data.get("corporate_reference")
    ]
  )
  result = {}
  for key, incoming in unique(statement.rows).items():
    stored = prior.get(key)
    if not incoming or not stored or not incoming.note or not stored.note:
      continue
    if (incoming.note == "***") != (stored.note == "***") or (
      incoming.note == stored.note and "original_note" in content(current[stored.key])
    ):
      result[incoming.key] = current[stored.key]
  return result


async def import_bill(
  graph: Graph, body: ImportBill, files: BillFiles = BillFiles()
) -> Data:
  block = await _bill_file(graph, body.file)
  file_id = row_id(block)
  methods = await graph.uow.relations.get_outgoing_many(
    (body.book,), content_prefix=edge(METHOD)
  )
  mapped = {relation.content.removeprefix(edge(METHOD)) for relation in methods}

  def report(receipt: Data, added: int, duplicates: int, status_changes: int) -> Data:
    return {
      **_receipt_defaults(receipt),
      "file": file_id,
      "added": added,
      "duplicates": duplicates,
      "changed_status": status_changes,
      "unmapped": sorted(set(receipt["methods"]) - mapped - {"微信支付", "支付宝支付"}),
      "warnings": _period_warnings(receipt, body),
    }

  linked = await graph.uow.blocks.get_incoming_blocks(
    file_id, edge("bill_file"), resolvers=(resolver("bill_import"),)
  )
  existing = await graph.nodes(row_id(row) for row in linked)
  receipts = [
    content(node.block) for node in existing.values() if body.book in node.targets("book")
  ]
  if body.bank_account:
    for receipt in receipts:
      if receipt["bank_account"] == body.bank_account:
        return report(receipt, 0, receipt["count"], 0)
    if any(receipt.get("bank_account_source") != "provided" for receipt in receipts):
      fail("bank_account", "指定账号与已导入的账单明细账号不符")
    # Different accounts can have byte-identical empty exports. There is no account
    # in such files, so only an explicit account assignment identifies the receipt.
  elif len(receipts) == 1:
    return report(receipts[0], 0, receipts[0]["count"], 0)
  elif receipts:
    fail("bank_account", "零笔文件已用于多个银行账号，请指定账号")

  statement = await _parse_bill(graph, block, body.bank_account, files)
  if statement.source in BANKS and not statement.bank_account:
    fail("bank_account", "零笔对公账单没有账号，请指定所属银行账号以记录覆盖期间")
  current = {
    data["key"]: block
    for block in await graph.children(body.book, "bill_row")
    if (data := content(block))
  }
  overlaps = _bank_overlaps(statement, current)
  rows = []
  provenance = []
  status_changes = 0
  refreshed = []
  for row in statement.rows:
    previous = current.get(row.key) or overlaps.get(row.key)
    if previous is None:
      rows.append(row)
    else:
      old = content(previous)
      if any(
        old.get(field, "") != getattr(row, field)
        for field in (
          "at",
          "amount",
          "direction",
          "kind",
          "method",
          "transfer",
          "fee",
          "mixed",
          "balance",
          "bank_peer",
          "booking_date",
          "corporate_reference",
        )
      ):
        fail(
          "file",
          "相同交易编号的资金字段与已导入的行冲突",
          file=file_id,
          number=row.number,
        )
      status_changes += old.get("latest_status", old["status"]) != row.status
      changes = {}
      if row.key in overlaps and old["note"] == "***":
        # Keep the original key and source links. Reconciliation uses the fuller note.
        changes.update(note=row.note, note_file=file_id, original_note=old["note"])
      if statement.exported_at and statement.exported_at > old.get("exported_at", ""):
        changes.update(
          latest_status=row.status, exported_at=statement.exported_at, status_file=file_id
        )
      if changes:
        previous.content = encoded({**old, **changes})
        refreshed.append(previous)
      provenance.append((row_id(previous), file_id, "bill_file"))

  receipt = _receipt(statement)
  blocks = await graph.add_blocks(
    [
      ("bill_import", receipt),
      *[
        (
          "bill_row",
          {
            **asdict(row),
            "key": row.key,
            "exported_at": statement.exported_at,
            "status_file": file_id,
          },
        )
        for row in rows
      ],
    ]
  )
  receipt_id = row_id(blocks[0])
  links = [(receipt_id, body.book, "book"), (receipt_id, file_id, "bill_file")]
  for created in blocks[1:]:
    links += [
      (row_id(created), body.book, "book"),
      (row_id(created), file_id, "bill_file"),
    ]
  await graph.links([*links, *provenance])
  for batch in batches(refreshed):
    await graph.uow.blocks.save_many(batch)
  return report(receipt, len(rows), len(provenance), status_changes)


def _coverage_ranges(
  files: list[Data], start: date, end: date
) -> tuple[list[Data], list[Data]]:
  intervals = sorted(
    (max(start, date.fromisoformat(row["start"])), min(end, date.fromisoformat(row["end"])))
    for row in files
    if row["start"] and row["end"]
  )
  merged: list[tuple[int, int]] = []
  for first, last in intervals:
    if first > last:
      continue
    a, b = first.toordinal(), last.toordinal()
    if merged and a <= merged[-1][1] + 1:
      merged[-1] = (merged[-1][0], max(merged[-1][1], b))
    else:
      merged.append((a, b))

  def interval(first: int, last: int) -> Data:
    return {
      "start": date.fromordinal(first).isoformat(),
      "end": date.fromordinal(last).isoformat(),
    }

  gaps = []
  next_day = start.toordinal()
  for first, last in merged:
    if next_day < first:
      gaps.append(interval(next_day, first - 1))
    next_day = last + 1
  if next_day <= end.toordinal():
    gaps.append(interval(next_day, end.toordinal()))
  return [interval(first, last) for first, last in merged], gaps


async def bill_coverage(graph: Graph, body: Coverage) -> Data:
  blocks = await graph.children(body.book, "bill_import")
  nodes = await graph.nodes(row_id(block) for block in blocks)
  files: defaultdict[str, list[Data]] = defaultdict(list)
  for node in nodes.values():
    receipt = _receipt_defaults(content(node.block))
    account = receipt["bank_account"]
    if not account or (body.bank_account and account != body.bank_account):
      continue
    files[account].append({**receipt, "file": node.targets("bill_file")[0]})
  if body.bank_account:
    files.setdefault(body.bank_account, [])
  else:
    method_links = await graph.uow.relations.get_outgoing_many(
      (body.book,), content_prefix=edge(METHOD)
    )
    mapped = {
      relation.content.removeprefix(edge(METHOD)): relation.to_ for relation in method_links
    }
    for method in bank_accounts([], mapped):
      files.setdefault(method.partition("(")[2][:-1], [])
  accounts = []
  for account, receipts in sorted(files.items()):
    covered, gaps = _coverage_ranges(receipts, body.start, body.end)
    accounts.append(
      {
        "bank_account": account,
        "covered": covered,
        "gaps": gaps,
        "files": sorted(receipts, key=lambda row: (row["start"], row["end"], row["file"])),
      }
    )
  return {
    "start": body.start.isoformat(),
    "end": body.end.isoformat(),
    "accounts": accounts,
  }


def methods_from(context: catalog.BookContext, book: int) -> dict[str, int]:
  prefix = edge(METHOD)
  return {
    rel.content.removeprefix(prefix): rel.to_
    for rel in context.nodes[book].links
    if rel.content.startswith(prefix)
  }


def _eligible(context: catalog.BookContext, account: int, categories: set[str]) -> bool:
  entry = context.accounts.get(account)
  return bool(
    entry
    and entry["postable"]
    and not entry["inactive"]
    and entry["commodity_id"] == context.settings["base_currency_id"]
    and entry["category"] in categories
  )


async def save_methods(graph: Graph, body: PaymentMethods) -> Data:
  context = await catalog.load_book(graph, body.book)
  existing = methods_from(context, body.book)
  changed = {
    key: account for key, account in body.methods.items() if account != existing.get(key)
  }
  if any(
    account is not None and not _eligible(context, account, {"asset", "liability"})
    for account in changed.values()
  ):
    fail("methods", "支付方式必须对应本账簿可记账的本位币资产或负债科目")
  removals = [
    row_id(link)
    for link in context.nodes[body.book].links
    if link.content.startswith(edge(METHOD))
    and link.content.removeprefix(edge(METHOD)) in changed
  ]
  if removals:
    await graph.uow.relations.delete_many(removals)
  await graph.links(
    [
      (body.book, account, METHOD + key)
      for key, account in changed.items()
      if account is not None
    ]
  )
  return {
    "methods": {
      key: value for key, value in (existing | changed).items() if value is not None
    }
  }


@dataclass
class Movement:
  funding: dict[int, Decimal]
  categories: list[tuple[Item, Decimal]]
  fee: Decimal


def movement(
  group: Group,
  methods: dict[str, int],
  transfer_account: int | None = None,
  funding_accounts: dict[int, int] | None = None,
) -> tuple[Movement, list[str]]:
  funding: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
  categories = []
  missing = set()
  fee_total = ZERO

  def fund(method: str, amount: Decimal, *, fallback: str = "", identity: int = 0) -> None:
    account = (
      (funding_accounts or {}).get(identity) or methods.get(method) or methods.get(fallback)
    )
    if account is None:
      missing.add(method or "未知资金来源")
    else:
      funding[account] += amount

  if group.counterpart or transfer_account:
    (item,) = group.primary
    amount = flow(item.row)
    fund(item.row.method, amount, identity=item.id)
    if transfer_account:
      funding[transfer_account] -= amount
    else:
      peer_bank = bank_for_method(group.counterpart)
      fallback = peer_bank.saved_card(group.counterpart[-5:-1]) if peer_bank else ""
      fund(group.counterpart, -amount, fallback=fallback)
  elif group.bank and group.primary[0].row.is_bank:
    for item in [*group.primary, *group.bank]:
      fund(item.row.method, flow(item.row), identity=item.id)
  else:
    bank = group.bank[0].row if group.bank else None
    split_bank = len(group.bank) > 1
    if split_bank:
      fallback = (
        group.primary[0].row.method if CARD.fullmatch(group.primary[0].row.method) else ""
      )
      for item in group.bank:
        fund(item.row.method, flow(item.row), fallback=fallback, identity=item.id)
    for item in group.primary:
      row = item.row
      detail = group.detail_for(item)
      amount = flow(row)
      if not split_bank:
        if bank:
          fallback = row.method if CARD.fullmatch(row.method) else ""
          bank_amount = flow(bank) if row.mixed else amount
          fund(bank.method, bank_amount, fallback=fallback, identity=group.bank[0].id)
          if row.mixed and amount != bank_amount:
            fund("支付宝余额", amount - bank_amount)
        else:
          fund(row.method, amount, identity=item.id)
      transfer = row.transfer or (detail.transfer if detail else "")
      fee = Decimal(row.fee)
      fee_total += fee
      if transfer:
        fund(transfer, -amount - fee)
      else:
        categories.append((item, -amount - fee))
  return Movement(dict(funding), categories, fee_total), sorted(missing)


def _refund(row: BillRow) -> bool:
  return (
    row.kind.endswith("-退款")
    or row.status in {"退款成功", "赔付成功"}
    or row.kind in {"退款", "消费退货"}
  )


def _category(body: Preview, item: Item, detail: BillRow | None, amount: Decimal):
  if item.id in body.overrides:
    return body.overrides[item.id]
  if rule := next((rule for rule in body.rules if rule.matches(item.row, detail)), None):
    return rule.account
  return body.default_expense if amount > 0 or _refund(item.row) else body.default_income


def _line(account: int, amount: Decimal, memo: str = "") -> Data:
  return {
    "account_id": account,
    "side": "debit" if amount > 0 else "credit",
    "value": str(abs(amount)),
    "memo": memo,
  }


def _entry(
  group: Group, body: Preview, context: catalog.BookContext, move: Movement
) -> tuple[Data | None, str]:
  lines = [
    _line(account, value) for account, value in sorted(move.funding.items()) if value
  ]
  for item, amount in move.categories:
    detail = group.detail_for(item)
    account = _category(body, item, detail, amount)
    if not account:
      return None, f"账单行 {item.id} 缺少分类"
    name = (detail or item.row).name[:250]
    lines.append(_line(account, amount, name))
  if move.fee:
    if not body.fee_account:
      return None, "缺少手续费分类"
    lines.append(_line(body.fee_account, move.fee, "支付手续费"))
  if len(lines) < 2 or not any(move.funding.values()):
    return None, "同一资金科目相互抵消，请检查映射"
  date_ = group.primary[0].row.day
  period = period_for(date_)
  if not accepts_postings(context.periods, period):
    return None, "会计期间已关闭"
  return {
    "date": date_,
    "memo": "；".join(sorted({line["memo"] for line in lines if line["memo"]}))[:4000]
    or group.primary[0].row.name,
    "reference": _reference(group),
    "evidence": sorted(item.id for item in group.items),
    "lines": lines,
  }, ""


def _reference(group: Group) -> str:
  return "bill:" + hashlib.sha256(group.primary[0].row.key.encode()).hexdigest()


@dataclass
class Existing:
  evidence: dict[int, set[int]]
  owners: dict[int, set[int]]
  states: dict[int, str]
  references: dict[str, int]
  documents: dict[int, Data]


async def _existing(graph: Graph, book: int) -> Existing:
  blocks = {row_id(block): block for block in await graph.children(book, "transaction")}
  documents = {identity: content(block) for identity, block in blocks.items()}
  reversed_ids = set()
  reversals = await graph.outgoing(documents, "reverses")
  for link in reversals:
    if documents[link.from_]["state"] == "posted":
      reversed_ids.add(link.to_)
      reversed_ids.add(link.from_)
  live = {
    identity: doc
    for identity, doc in documents.items()
    if doc["state"] != "void" and identity not in reversed_ids
  }
  evidence: defaultdict[int, set[int]] = defaultdict(set)
  owners: defaultdict[int, set[int]] = defaultdict(set)
  for link in await graph.outgoing(live, "evidence"):
    evidence[link.from_].add(link.to_)
    owners[link.to_].add(link.from_)
  return Existing(
    evidence,
    owners,
    {identity: doc["state"] for identity, doc in live.items()},
    {doc["reference"]: identity for identity, doc in live.items() if doc.get("reference")},
    live,
  )


@dataclass
class Plan:
  rows: list[Data]
  token: str
  total: int
  methods: dict[str, int]
  summary: Data
  funding_accounts: dict[int, int]
  existing: Existing
  remaining: int
  reviewed_ids: set[int]


def _counts_as(row: Data, filtering: str) -> bool:
  return (
    filtering == "all"
    or filtering == row["status"]
    or (filtering == "inferred" and bool(row["inferred"]))
    or (filtering == "suspected" and bool(row["duplicates"]))
    or (filtering == "unposted" and row["status"] not in {"posted", "ignored", "excluded"})
  )


def _pending_reason(group: Group, missing: list[str]) -> str:
  if group.pending:
    return group.pending
  if missing:
    return (
      "请用 funding_accounts 逐笔指定资金科目，或用 accounting_bill_map 保存支付方式映射"
    )
  return ""


def _net_by_account(entries: list[Data]) -> dict[int, Decimal]:
  result: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
  for line in entries:
    if line.get("base_value") is None:
      return {}
    amount = Fraction(line["base_value"])
    # Bill amounts are cents. Non-cent postings cannot be silently matched.
    scaled = amount * 100
    if scaled.denominator != 1:
      return {}
    value = Decimal(scaled.numerator).scaleb(-2)
    result[line["account_id"]] += value if line["side"] == "debit" else -value
  return dict(result)


def remember_entries(doc: Data, expected: Data | None = None) -> None:
  net = {
    str(account): str(value) for account, value in _net_by_account(doc["lines"]).items()
  }
  doc[ACTUAL] = net
  doc[EXPECTED] = net if expected is None else expected


def _net(net: Data) -> dict[int, Decimal]:
  return {int(account): Decimal(value) for account, value in net.items()}


def _allocations(group: Group, owners: set[int], existing: Existing) -> dict[int, set[int]]:
  # Primary evidence and its merchant detail identify a share of a common debit.
  # An owner holding only the bank row owns the whole debit.
  all_parts = {item.id for item in group.primary}
  detail_parts = {detail.id: primary.id for primary, detail in group.details}
  if group.bank and group.primary[0].row.is_bank:
    return {owner: all_parts for owner in owners}
  shares = {}
  for owner in owners:
    evidence = existing.evidence[owner]
    primary = all_parts & evidence
    primary.update(detail_parts[item] for item in evidence & detail_parts.keys())
    shares[owner] = primary or all_parts
  return shares


def _difference(  # noqa: PLR0913
  group: Group,
  actual: dict[int, Decimal],
  context: catalog.BookContext,
  args: Preview,
  move: Movement,
  baseline: Data | None,
) -> Data:
  expected = {account: value for account, value in move.funding.items() if value}
  funds = {
    account: value
    for account, value in actual.items()
    if value and _eligible(context, account, {"asset", "liability"})
  }
  difference = (
    {"expected_funds": expected, "actual_funds": funds} if expected != funds else {}
  )
  expense_kinds = {"expense", "cost", "income"}
  recorded = {
    account: value
    for account, value in actual.items()
    if value and _eligible(context, account, expense_kinds)
  }
  if baseline is not None:
    categories = {
      account: value
      for account, value in _net(baseline).items()
      if value and _eligible(context, account, expense_kinds)
    }
  else:
    categories = None
  assignment = [
    (_category(args, item, group.detail_for(item), amount), amount)
    for item, amount in move.categories
  ]
  if all(account is not None for account, _ in assignment) and (
    not move.fee or args.fee_account
  ):
    expected_categories: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
    for account, amount in assignment:
      if account is not None:
        expected_categories[account] += amount
    if move.fee and args.fee_account:
      expected_categories[args.fee_account] += move.fee
    categories = {account: value for account, value in expected_categories.items() if value}
  if categories is not None and recorded != categories:
    difference.update(expected_categories=categories, actual_categories=recorded)
  return {
    kind: {account: str(amount) for account, amount in amounts.items()}
    for kind, amounts in difference.items()
  }


def _slice(group: Group, primary: set[int]) -> Group:
  return replace(
    group,
    primary=[item for item in group.primary if item.id in primary],
    details=[(item, detail) for item, detail in group.details if item.id in primary],
  )


def _plan_row(  # noqa: PLR0913
  group: Group,
  args: Preview,
  context: catalog.BookContext,
  mappings: dict[str, int],
  existing: Existing,
  postings: dict[int, dict[int, Decimal]],
  display: dict[int, tuple[str, int | None]],
  funding_accounts: dict[int, int],
  omitted: set[int],
  independent: set[int],
  duplicates: dict[int, set[int]],
) -> Data:
  items = group.items
  ids = {item.id for item in items}
  owners = set().union(*(existing.owners.get(item.id, set()) for item in items))
  first = group.primary[0]
  bank_transfer = first.row.is_bank and not group.bank and len(group.primary) == 1
  explicit_transfer = (
    args.transfer_accounts.get(first.id)
    if bank_transfer and group.unclear_transfer
    else None
  )
  move, missing = movement(group, mappings, explicit_transfer, funding_accounts)
  reason = _pending_reason(group, missing)
  if (
    first.id in independent
    and first.id in funding_accounts
    and first.row.transfer
    and not first.row.mixed
    and not missing
  ):
    reason = ""
  if group.bank and not first.row.is_bank:
    bank_funding = {
      funding_accounts.get(item.id) or mappings.get(item.row.method) for item in group.bank
    }
    if len(bank_funding) != 1 or any(
      item.id in funding_accounts and funding_accounts[item.id] not in bank_funding
      for item in group.primary
    ):
      reason = "逐笔资金科目与对应银行流水的科目不一致，请核对映射"
  if bank_transfer and not group.counterpart and not missing:
    if group.unclear_transfer and (explicit_transfer or first.id in args.overrides):
      reason = ""
  tx = next(iter(owners)) if len(owners) == 1 else None
  proposal = None
  additions = {}
  differences = {}
  shares = _allocations(group, owners, existing)
  unclaimed = {item.id for item in group.primary}
  overlap = False
  parts = {}
  for owner, share in sorted(shares.items()):
    overlap |= not share <= unclaimed
    unclaimed -= share
    part = parts[owner] = _slice(group, share)
    additions[owner] = sorted({item.id for item in part.items} - existing.evidence[owner])
  complete = not (overlap or unclaimed or any(additions.values())) and all(
    existing.states[owner] == "posted" for owner in owners
  )
  inactive = {existing.states[owner] for owner in owners} & INACTIVE_DRAFT_STATES
  missing_share = False
  if not complete and not inactive:
    for owner, part in parts.items():
      part_move, part_missing = movement(
        part, mappings, explicit_transfer, funding_accounts
      )
      if difference := _difference(
        part,
        postings[owner],
        context,
        args,
        part_move,
        existing.documents[owner].get(EXPECTED),
      ):
        differences[owner] = difference
      missing_share |= bool(part_missing)
  proposed_group = _slice(group, unclaimed)
  suspect = sorted({peer for identity in ids for peer in duplicates.get(identity, ())})
  source_problem = bool(reason)
  if inactive:
    status = "held" if "held" in inactive else "excluded"
    reason = "已有搁置或排除的凭证，请在凭证复核中恢复后处理"
  elif ignored(first.row) or (first.id in omitted and not owners):
    status = "ignored"
  elif complete:
    status, reason = "posted", ""
  elif suspect:
    status, reason = (
      "pending",
      (
        "疑似重复。核对列出的账单行及凭证，用 matches 指定相同交易，"
        "或用 separate_from 逐对确认不同交易"
      ),
    )
  elif overlap or (unclaimed and _reference(proposed_group) in existing.references):
    status, reason = "pending", "已有凭证重复认领资金，请删除重复草稿或冲销重复凭证"
  elif owners and (differences or missing_share or reason):
    status = "pending"
    if differences or missing_share:
      reason = (
        "与已有凭证的资金或分类不一致。请核对差异，修改或删除草稿，"
        "或冲销已记账凭证后重新生成"
      )
  elif unclaimed:
    if reason:
      status = "pending"
    else:
      remaining, other_missing = movement(
        proposed_group, mappings, explicit_transfer, funding_accounts
      )
      if other_missing:
        status, reason = "pending", _pending_reason(proposed_group, other_missing)
      else:
        proposal, reason = _entry(proposed_group, args, context, remaining)
        status = "ready" if proposal else "pending"
  elif any(additions.values()):
    status, reason = "link", "已有凭证资金一致，只补原始资料，保留摘要和分录"
  else:
    status = (
      "posted" if all(existing.states[owner] == "posted" for owner in owners) else "draft"
    )
  category_only = bool(differences) and all(
    "expected_funds" not in delta for delta in differences.values()
  )
  if status not in {"link", "ready"} and not (
    category_only
    and not (missing_share or overlap or suspect or unclaimed or source_problem)
  ):
    additions = {}
  if status == "pending" and not suspect and first.row.source == "meituan":
    reason += (
      "。可补导资金流水，用 independent 和 funding_accounts 请求单独入账并复核疑似重复，"
      "或用 ignore 忽略"
    )
  return {
    "date": group.primary[0].row.day,
    "status": status,
    "reason": reason,
    "voucher": tx,
    "ownership_conflict": overlap,
    "conflicting_vouchers": sorted(owners)
    if status == "pending" and len(owners) > 1
    else [],
    "attach": additions.get(tx, []) if tx is not None and len(group.primary) == 1 else [],
    "shared_attach": additions if len(group.primary) > 1 else {},
    "attachments": {owner: values for owner, values in additions.items() if values},
    "shared_bank": group.bank[0].id
    if len(group.primary) > 1 and group.bank and not first.row.is_bank
    else None,
    "differences": differences,
    "duplicates": [
      {"row": peer, "vouchers": sorted(existing.owners.get(peer, ()))} for peer in suspect
    ],
    "vouchers": sorted(owners),
    "confirmed_independent": first.id in independent and len(items) == 1,
    "confirmed_ignore": first.id in omitted and not owners,
    "proposal": proposal,
    "inferred": sorted(group.inferred),
    "unmapped": missing if status == "pending" else [],
    "primary_count": len(group.primary),
    "items": [
      {
        "id": item.id,
        "source": item.row.source,
        "number": item.row.number,
        "corporate_reference": item.row.corporate_reference,
        "booking_date": item.row.booking_date,
        "at": item.row.at,
        "kind": item.row.kind,
        "name": item.row.name[:250],
        "party": item.row.party[:160],
        "amount": item.row.amount,
        "direction": item.row.direction,
        "method": item.row.method,
        "status": display[item.id][0],
        "status_file": display[item.id][1],
      }
      for item in items
    ],
  }


async def plan(
  graph: Graph,
  body: Preview,
  *,
  evidence_rows: set[int] | None = None,
) -> tuple[Plan, catalog.BookContext]:
  context = await catalog.load_book(graph, body.book)
  base = context.nodes[context.settings["base_currency_id"]].block
  if content(base)["code"] != "CNY":
    fail("book", "个人账单要求人民币本位币账簿")
  if body.start and body.end and body.start > body.end:
    fail("start", "起始日期晚于结束日期")
  classifications = {
    *body.overrides.values(),
    *(rule.account for rule in body.rules),
    body.default_expense,
    body.default_income,
  }
  if any(
    account is not None and not _eligible(context, account, {"income", "expense", "cost"})
    for account in classifications
  ):
    fail("account", "分类必须对应本账簿可记账的本位币收入、成本或费用科目")
  if body.fee_account and not _eligible(context, body.fee_account, {"expense", "cost"}):
    fail("fee_account", "手续费科目必须是本账簿可记账的本位币成本或费用科目")
  mappings = {
    method: account
    for method, account in methods_from(context, body.book).items()
    if _eligible(context, account, {"asset", "liability"})
  }
  if any(
    not _eligible(context, account, {"asset", "liability"})
    for account in [
      *body.transfer_accounts.values(),
      *body.funding_accounts.values(),
      *(
        rule.funding_account
        for rule in body.resolutions
        if rule.funding_account is not None
      ),
    ]
  ):
    fail("transfer_accounts", "转账对方必须是本账簿可记账的人民币资金科目")
  records = {
    row_id(block): content(block) for block in await graph.children(body.book, "bill_row")
  }
  by_id = {identity: Item(identity, _stored_row(row)) for identity, row in records.items()}
  display: dict[int, tuple[str, int | None]] = {
    identity: (
      str(row.get("latest_status", row["status"])),
      cast(int | None, row.get("status_file")),
    )
    for identity, row in records.items()
  }
  receipts = [content(block) for block in await graph.children(body.book, "bill_import")]
  coverage = [
    BankPeriod(row["source"], row["bank_account"], row["start"], row["end"])
    for row in receipts
    if row["bank_account"]
  ]
  existing = await _existing(graph, body.book)
  book_links = context.nodes[body.book].links
  matches = {
    (int(link.content.removeprefix(edge(MATCH))), link.to_)
    for link in book_links
    if link.content.startswith(edge(MATCH))
  }
  separate = {
    frozenset((int(link.content.removeprefix(edge(DISTINCT))), link.to_))
    for link in book_links
    if link.content.startswith(edge(DISTINCT))
  }
  restore = set(body.restore)
  match_restore = _match_restore(matches, restore)
  matches = {
    (bank, other)
    for bank, other in matches
    if bank not in body.matches and not match_restore.intersection((bank, other))
  }
  separate = {pair for pair in separate if not pair & restore}
  matches.update(_match_pairs(body))
  independent = {
    link.to_
    for link in context.nodes[body.book].links
    if link.content == edge("bill_independent")
  }
  omitted = {
    link.to_
    for link in context.nodes[body.book].links
    if link.content == edge("bill_ignore")
  }
  independent.difference_update(body.restore)
  omitted.difference_update(body.restore)
  independent.update(body.independent)
  omitted.update(body.ignore)
  saved_funding = {
    int(link.content.removeprefix(edge(FUNDING))): link.to_
    for link in context.nodes[body.book].links
    if link.content.startswith(edge(FUNDING))
    and _eligible(context, link.to_, {"asset", "liability"})
  }
  funding_accounts = saved_funding | body.funding_accounts
  manual_ids = {identity for pair in matches for identity in pair}
  if manual_ids - by_id.keys():
    fail("matches", "指定账单行不属于本账簿")
  if manual_ids & omitted or omitted & independent:
    fail("matches", "指定的证据已被忽略")
  try:
    explicit_groups = manual_groups(
      by_id, matches, mappings, funding_accounts, bank_accounts(coverage, mappings)
    )
  except ValueError as error:
    fail("matches", str(error))
  if body.resolutions:
    eligible = [
      item
      for group in reconcile(
        list(by_id.values()),
        mappings,
        coverage,
        independent=independent,
        omitted=omitted,
        matches=explicit_groups,
        separate=separate,
      )
      if group.pending
      for item in group.primary
      if item.id not in independent
      and item.id not in omitted
      and not existing.owners.get(item.id)
    ]
    for item in eligible:
      for rule in body.resolutions:
        if rule.matches(item.row, None):
          (independent if rule.decision == "independent" else omitted).add(item.id)
          if rule.funding_account is not None:
            funding_accounts.setdefault(item.id, rule.funding_account)
          break
  named = (
    set(body.independent)
    | set(body.ignore)
    | set(body.restore)
    | body.funding_accounts.keys()
  )
  if named - by_id.keys() or set(body.ignore) & existing.owners.keys():
    fail("rows", "只可处置本账簿的行，忽略前须删除草稿或冲销已有凭证")
  if manual_ids & omitted or omitted & independent:
    fail("matches", "指定的证据已被忽略")
  for identity in body.transfer_accounts:
    if identity not in by_id or not by_id[identity].row.is_bank:
      fail("rows", "指定独立交易或转账对方时必须使用本账簿的银行行 ID")
  signatures = _duplicate_keys(by_id, mappings, funding_accounts)
  amounts = {}
  merchants = set()
  for identity in signatures:
    row = by_id[identity].row
    if row.source == "meituan":
      # A credit purchase already identifies the funding liability.
      if row.method == "美团月付":
        continue
      merchants.add(identity)
    amounts[identity] = (row.day, flow(row))

  def can_be_duplicate(identity: int, peer: int) -> bool:
    return identity != peer and (
      bool(signatures.get(identity, set()) & signatures.get(peer, set()))
      or (
        (identity in merchants) != (peer in merchants)
        and amounts.get(identity) == amounts.get(peer)
      )
    )

  for identity, peers in body.separate_from.items():
    if not peers or any(not can_be_duplicate(identity, peer) for peer in peers):
      fail(
        "separate_from", "指定行必须是同日同额的美团与资金流水，或同资金账户的疑似重复行"
      )
    separate.update(frozenset((identity, peer)) for peer in peers)
  if any(frozenset(pair) in separate for pair in matches):
    fail("separate_from", "同一对行不能同时指定为同一交易和不同交易")
  selected = evidence_rows if evidence_rows is not None else set(body.rows)
  start = body.start.isoformat() if body.start else ""
  end = body.end.isoformat() if body.end else "9999-12-31"
  reconciled = reconcile(
    list(by_id.values()),
    mappings,
    coverage,
    matches=explicit_groups,
    independent=independent,
    omitted=omitted,
    separate=separate,
  )
  standalone = {group.primary[0].id for group in reconciled if len(group.items) == 1}
  group_ids = {item.id: group.primary[0].id for group in reconciled for item in group.items}
  groups = [
    group
    for group in reconciled
    if start <= group.primary[0].row.day <= end
    and (not selected or any(item.id in selected for item in group.items))
  ]
  checking = {
    owner
    for group in groups
    for item in group.items
    for owner in existing.owners.get(item.id, ())
    if existing.states[owner] not in INACTIVE_DRAFT_STATES
  }
  by_key = defaultdict(list)
  for identity, keys in signatures.items():
    for key in keys:
      by_key[key].append(identity)
  duplicates: defaultdict[int, set[int]] = defaultdict(set)
  standalone_requests = standalone | set(body.independent)
  for identity in independent - omitted:
    for key in signatures.get(identity, ()):
      for peer in by_key[key]:
        if peer == identity or peer in omitted or frozenset((peer, identity)) in separate:
          continue
        if identity in standalone_requests:
          duplicates[identity].add(peer)
        if peer in standalone_requests and existing.owners.get(identity):
          duplicates[peer].add(identity)

  # Review merchant details whose funding account is unproven across accounts.
  by_amount = defaultdict(list)
  for peer in amounts.keys() - merchants - omitted:
    by_amount[amounts[peer]].append(peer)
  for identity in merchants & (standalone | independent) - omitted:
    for peer in by_amount[amounts[identity]]:
      if (
        group_ids.get(peer) == group_ids.get(identity)
        or frozenset((peer, identity)) in separate
      ):
        continue
      duplicates[identity].add(peer)
      if existing.owners.get(identity):
        duplicates[peer].add(identity)
  postings = {
    owner: _net(existing.documents[owner][ACTUAL])
    for owner in checking
    if ACTUAL in existing.documents[owner]
  }
  for batch in batches(sorted(checking - postings.keys())):
    postings.update(
      {
        owner: _net_by_account(lines)
        for owner, lines in (await graph.postings(batch, dimensions=False)).items()
      }
    )

  rows = [
    _plan_row(
      group,
      body,
      context,
      mappings,
      existing,
      postings,
      display,
      funding_accounts,
      omitted,
      independent,
      duplicates,
    )
    for group in groups
  ]
  filtered = [row for row in rows if _counts_as(row, body.status)]
  saved_ignored = {link.to_ for link in book_links if link.content == edge("bill_ignore")}
  saved_decisions = saved_ignored | {
    link.to_ for link in book_links if link.content == edge("bill_independent")
  }
  for link in book_links:
    if link.content.startswith((edge(MATCH), edge(DISTINCT))):
      saved_decisions.update((int(link.content.rsplit(":", 1)[1]), link.to_))
  actionable = [
    row
    for row in filtered
    if row["status"] == "ready"
    or row["attachments"]
    or (row["confirmed_ignore"] and row["items"][0]["id"] not in saved_ignored)
    or any(item["id"] in restore & saved_decisions for item in row["items"])
  ]
  if evidence_rows is not None:
    page, remaining = rows, 0
  elif body.detail:
    page = filtered[body.offset : body.offset + body.limit]
    remaining = 0
  else:
    limit = body.batch_size if isinstance(body, Generate) else 300
    page = actionable[:limit]
    remaining = max(0, len(actionable) - limit)
  payload = encoded(
    {
      "args": body.model_dump(mode="json", exclude={"token", "batch_size", "post"}),
      "rows": rows,
    }
  )
  return Plan(
    page,
    hashlib.sha256(payload.encode()).hexdigest(),
    len(filtered),
    mappings,
    _summarize(filtered, body.group_by, body.offset)
    if not body.detail and evidence_rows is None
    else {},
    funding_accounts,
    existing,
    remaining,
    {item["id"] for row in (page if body.detail else rows) for item in row["items"]},
  ), context


def _duplicate_keys(
  rows: dict[int, Item],
  mappings: dict[str, int],
  funding: dict[int, int],
) -> dict[int, set]:
  keys = {}
  for identity, item in rows.items():
    row = item.row
    if ignored(row):
      continue
    card = CARD.fullmatch(row.method)
    bank = BANKS[row.source].name if row.bank_account else card[1] if card else ""
    tail = row.bank_account[-4:] if row.bank_account else card[3] if card else ""
    account = funding.get(identity) or mappings.get(row.method)
    aliases = [("card", f"{bank}/{tail}")] if tail else []
    if account:
      aliases.append(("account", str(account)))
    keys[identity] = {(row.day, flow(row), alias) for alias in aliases}
  return keys


def _summarize(rows: list[Data], by: str, offset: int) -> Data:
  def bucket():
    return [0, ZERO]

  statuses = defaultdict(bucket)
  reasons = defaultdict(bucket)
  subjects = defaultdict(bucket)

  def add(target, key, value):
    target[key][0] += 1
    target[key][1] += value

  inferred = 0
  for row in rows:
    inferred += bool(row["inferred"])
    # Use the platform amount when a bank row is supporting evidence.
    items = row["items"][: row["primary_count"]]
    amount = sum((Decimal(item["amount"]) for item in items), ZERO)
    add(statuses, row["status"], amount)
    if row["status"] == "pending":
      reason = re.sub(r"账单行 \d+ 缺少分类", "缺少收支分类", row["reason"])
      add(reasons, reason, amount)
    if row["status"] in {"pending", "ready"}:
      for item in items:
        add(subjects, item[by] or item["name"], Decimal(item["amount"]))

  def top(values, limit, start=0):
    ordered = sorted(values.items(), key=lambda item: (-item[1][0], item[0]))
    return {
      "groups": [
        {"key": key, "count": count, "amount": str(amount)}
        for key, (count, amount) in ordered[start : start + limit]
      ],
      "total_groups": len(ordered),
      "other_count": sum(count for _, (count, _) in ordered[start + limit :]),
      "other_amount": str(
        sum((amount for _, (_, amount) in ordered[start + limit :]), ZERO)
      ),
    }

  return {
    "inferred": inferred,
    "statuses": top(statuses, 9),
    "pending_reasons": top(reasons, 12),
    "by": by,
    "subjects": top(subjects, 12, offset),
  }


async def preview(graph: Graph, body: Preview) -> Data:
  result, _ = await plan(graph, body)
  if not body.detail:
    return {"total": result.total, "summary": result.summary, "token": result.token}
  return {
    "rows": result.rows,
    "token": result.token,
    "total": result.total,
    "methods": result.methods,
  }


async def generate(graph: Graph, body: Generate) -> Data:
  result, context = await plan(graph, body)
  if result.token != body.token:
    fail("token", "预览内容已变，请重新预览", 409)
  recorded = []
  links = []
  book_links = context.nodes[body.book].links
  decisions = {
    (link.content, link.to_): row_id(link)
    for link in book_links
    if link.content in {edge("bill_independent"), edge("bill_ignore")}
  }
  included = result.reviewed_ids
  restored = set(body.restore) & included
  replaced = [identity for (_, target), identity in decisions.items() if target in restored]
  pair_links = {
    (link.content, link.to_): row_id(link)
    for link in book_links
    if link.content.startswith((edge(MATCH), edge(DISTINCT)))
  }
  requested_matches = _match_pairs(body)
  match_restore = _match_restore(
    {
      (int(label.rsplit(":", 1)[1]), target)
      for label, target in pair_links
      if label.startswith(edge(MATCH))
    },
    restored,
  )
  for (label, target), rel in pair_links.items():
    identity = int(label.rsplit(":", 1)[1])
    if label.startswith(edge(MATCH)):
      remove = bool({identity, target} & match_restore) or (
        identity in included
        and identity in body.matches
        and (identity, target) not in requested_matches
      )
    else:
      remove = bool({identity, target} & restored)
    if remove:
      replaced.append(rel)
  for prefix, pairs in (
    (MATCH, sorted(requested_matches)),
    (
      DISTINCT,
      (
        (identity, peer) for identity, peers in body.separate_from.items() for peer in peers
      ),
    ),
  ):
    for identity, target in pairs:
      if not {identity, target} & included:
        continue
      label = prefix + str(identity)
      if (
        pair_links.get((edge(label), target)) is None
        or pair_links[edge(label), target] in replaced
      ):
        links.append((body.book, target, label))
  funding_links = {
    link.content: link for link in book_links if link.content.startswith(edge(FUNDING))
  }
  linked = set()
  for row in result.rows:
    identity = row["items"][0]["id"]
    for marker, valid in [
      (
        "bill_independent",
        row["confirmed_independent"] and row["status"] in {"ready", "draft", "posted"},
      ),
      ("bill_ignore", row["confirmed_ignore"] and row["status"] == "ignored"),
    ]:
      if valid and (identity in restored or (edge(marker), identity) not in decisions):
        links.append((body.book, identity, marker))
    for owner, evidence in row["attachments"].items():
      linked.add(owner)
      links.extend((owner, item, "evidence") for item in evidence)
    if row["status"] == "ready":
      for identity in row["proposal"]["evidence"]:
        target = result.funding_accounts.get(identity)
        label = f"{FUNDING}{identity}"
        previous = funding_links.get(edge(label))
        if target and (previous is None or target != previous.to_):
          if previous is not None:
            replaced.append(row_id(previous))
          links.append((body.book, target, label))
      voucher = Voucher.model_validate(row["proposal"])
      doc = journal.prepare_voucher(context, voucher, "normal", set(), None)
      period = period_for(doc["date"])
      issues = journal.check_entry(
        doc,
        doc["lines"],
        context.accounts,
        context.settings["base_currency_id"],
        doc["currency_id"],
        period,
        period_open=True,
      )
      if issues:
        fail("voucher", "账单生成的分录无效", issues=issues)
      remember_entries(doc)
      recorded.append(doc)
  blocks = await graph.add_blocks(
    [("transaction", journal.voucher_header(doc)) for doc in recorded]
  )
  new = []
  entries = []
  for block, doc in zip(blocks, recorded, strict=True):
    identity = row_id(block)
    links.extend([(identity, body.book, "book"), *journal.voucher_links(doc, identity)])
    entries.append((identity, doc["lines"]))
    new.append({"id": identity, "evidence": doc["evidence"]})
  if replaced:
    await graph.uow.relations.delete_many(set(replaced))
  await graph.links(list(dict.fromkeys(links)))
  await graph.append_postings(entries)
  if body.post and new:
    await journal.post_many(
      graph, body.book, [item["id"] for item in new], None, bill_reviewed=True
    )
  if body.detail:
    return {"drafts": new, "linked": sorted(linked)} | (
      {"posted": len(new)} if body.post else {}
    )
  next_token = (await plan(graph, body))[0].token if result.remaining else None
  return {
    "generated": len(new),
    "linked": len(linked),
    "posted": len(new) if body.post else 0,
    "next_token": next_token,
  }


async def require_unclaimed(
  graph: Graph,
  book: int,
  evidence: dict[int, set[int]],
  *,
  proposing: bool = False,
) -> None:
  selected = {
    row_id(block)
    for batch in batches(sorted(set().union(*evidence.values())))
    for block in await graph.uow.blocks.get_many(batch)
    if block.resolver == resolver("bill_row")
  }
  if not selected:
    return
  review, _ = await plan(graph, Preview(book=book, status="all"), evidence_rows=selected)
  existing = review.existing
  shared = {
    row["shared_bank"]: set(row["vouchers"])
    for row in review.rows
    if row["shared_bank"] and not row["ownership_conflict"]
  }
  for tx, ids in evidence.items():
    for identity in ids & selected:
      owners = existing.owners.get(identity, set()) - {tx}
      if owners and not ({tx} | owners) <= shared.get(identity, set()):
        fail(
          "evidence",
          "账单行已由有效凭证引用。请用账单对账补证据，或先删除重复草稿、冲销错误凭证",
          409,
          row=identity,
          vouchers=sorted(owners),
        )
  for row in review.rows:
    owners = set(row["vouchers"])
    ids = {item["id"] for item in row["items"]}
    duplicate_owners = {owner for peer in row["duplicates"] for owner in peer["vouchers"]}
    if (
      row["ownership_conflict"]
      or ((owners or proposing) and duplicate_owners - owners)
      or (
        row["status"] == "pending"
        and row["duplicates"]
        and len(row["items"]) == 1
        and row["items"][0]["source"] == "meituan"
      )
      or (
        proposing
        and any(
          owners - {tx} and ids & (refs - existing.evidence.get(tx, set()))
          for tx, refs in evidence.items()
        )
      )
    ):
      fail(
        "evidence",
        "同一资金变动已有凭证，请先处理账单预览中的归属冲突",
        409,
        rows=sorted(ids),
        vouchers=sorted(owners),
      )


async def post_bills(graph: Graph, body: PostBills) -> Data:
  if not (body.vouchers or body.start or body.end):
    fail("start", "请指定账单日期范围或已复核的凭证 ID")
  if body.start and body.end and body.start > body.end:
    fail("start", "起始日期晚于结束日期")
  start = body.start.isoformat() if body.start else ""
  end = body.end.isoformat() if body.end else "9999-12-31"
  candidates = {}
  skipped = []
  for block in await graph.children(body.book, "transaction"):
    row = content(block)
    if (
      not (row.get("reference") or "").startswith("bill:")
      or not start <= row["date"] <= end
    ):
      continue
    identity = row_id(block)
    if row["state"] == "draft":
      candidates[identity] = row["date"]
    elif row["state"] in INACTIVE_DRAFT_STATES and (
      not body.vouchers or identity in body.vouchers
    ):
      skipped.append({"id": identity, "state": row["state"]})
  skipped.sort(key=lambda item: item["id"])
  if body.vouchers and set(body.vouchers) - candidates.keys():
    fail(
      "vouchers",
      "存在不在本账簿、本日期范围内或不可过账的账单草稿",
      skipped=skipped,
    )
  ordered = sorted(
    body.vouchers or candidates, key=lambda identity: (candidates[identity], identity)
  )
  selected = list(dict.fromkeys(ordered))[: body.limit]
  docs = await journal.post_many(graph, body.book, selected, None)
  return {
    "posted": len(docs),
    "remaining": len(set(ordered)) - len(docs),
    "first": docs[0]["id"] if docs else None,
    "last": docs[-1]["id"] if docs else None,
    **({"skipped": skipped} if skipped else {}),
  }
