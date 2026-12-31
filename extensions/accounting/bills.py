"""Import bill evidence and turn a reviewed reconciliation into draft vouchers."""

import asyncio
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, fields, replace
from datetime import date
from fractions import Fraction
from decimal import Decimal
import hashlib
import re
from typing import Annotated, Literal

from pydantic import Field, model_validator

from inkcre_core.business.info_base.files import FileError, read_file, resolve_file

from inkcre_core.schemas.info_base.block import BlockModel
from . import catalog, journal
from .bill_formats import (
  BillError,
  BillRow,
  BillSource,
  CARD,
  Statement,
  ZERO,
  parse_statement,
)
from .bill_matching import (
  Group,
  Item,
  bank_accounts,
  flow,
  ignored,
  manual_groups,
  reconcile,
)
from .domain import (
  BookKey,
  Category,
  ID,
  INACTIVE_DRAFT_STATES,
  Input,
  Name,
  Voucher,
  fail,
  period_for,
)
from .graph import (
  Data,
  Graph,
  Node,
  batches,
  content,
  edge,
  encoded,
  resolver,
  row_id,
)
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


class BillBook(BookKey):
  pass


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
  source: BillSource | None = None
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
  rows: list[ID] = Field(default_factory=list, max_length=200)
  offset: Annotated[int, Field(ge=0)] = 0
  limit: Annotated[int, Field(ge=1, le=60)] = 30
  rules: list[Rule] = Field(default_factory=list, max_length=100)
  overrides: dict[int, ID] = Field(default_factory=dict, max_length=200)
  matches: dict[int, ID | Annotated[list[ID], Field(min_length=1, max_length=200)]] = Field(
    default_factory=dict, max_length=200
  )
  separate_from: dict[int, list[ID]] = Field(default_factory=dict, max_length=200)
  independent: list[ID] = Field(default_factory=list, max_length=200)
  ignore: list[ID] = Field(default_factory=list, max_length=200)
  restore: list[ID] = Field(default_factory=list, max_length=200)
  funding_accounts: dict[int, ID] = Field(default_factory=dict, max_length=200)
  resolutions: list[ResolutionRule] = Field(default_factory=list, max_length=50)
  transfer_accounts: dict[int, ID] = Field(default_factory=dict, max_length=200)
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
  vouchers: list[ID] = Field(default_factory=list, max_length=500)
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


async def _parse_bill(graph: Graph, block: BlockModel, account: str | None) -> Statement:
  try:
    statement = await asyncio.to_thread(parse_statement, await read_file(graph.uow, block))
  except (FileError, BillError) as error:
    fail("file", str(error), file=row_id(block))
  if account and statement.source != "ccb":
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


async def inspect_bill(graph: Graph, body: ImportBill) -> Data:
  block = await _bill_file(graph, body.file)
  receipt = _receipt(await _parse_bill(graph, block, body.bank_account))
  return {**receipt, "file": row_id(block), "warnings": _period_warnings(receipt, body)}


async def import_bill(graph: Graph, body: ImportBill) -> Data:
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

  existing = await graph.nodes(
    (), members=[((file_id,), "bill_file", ("bill_import",))], prefix="book"
  )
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

  statement = await _parse_bill(graph, block, body.bank_account)
  if statement.source == "ccb" and not statement.bank_account:
    fail("bank_account", "零笔对公账单没有账号，请指定所属银行账号以记录覆盖期间")
  keys = {row.key for row in statement.rows}
  current = {
    data["key"]: (identity, data)
    for identity, _, data in await graph.records(body.book, "bill_row")
    if data and data["key"] in keys
  }
  rows = []
  provenance = []
  status_changes = 0
  refreshed = {}
  for row in statement.rows:
    previous = current.get(row.key)
    if previous is None:
      rows.append(row)
    else:
      identity, old = previous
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
      if statement.exported_at and statement.exported_at > old.get("exported_at", ""):
        old.update(
          latest_status=row.status, exported_at=statement.exported_at, status_file=file_id
        )
        refreshed[identity] = old
      provenance.append((identity, file_id, "bill_file"))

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
  links = [
    (row_id(block), target, label)
    for block in blocks
    for target, label in ((body.book, "book"), (file_id, "bill_file"))
  ]
  await graph.links([*links, *provenance])
  await graph.write_many(refreshed)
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
  nodes = await graph.nodes(
    (), members=[((body.book,), "book", ("bill_import",))], prefix="bill_file"
  )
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
      relation.content.removeprefix(edge(METHOD)): relation.to_block_id
      for relation in method_links
    }
    for account in bank_accounts([], mapped):
      files.setdefault(account, [])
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


class _BillAccounts:
  """Eligible base-currency accounts for one review of a book."""

  def __init__(self, context: catalog.BookContext):
    self.book = context
    by_kind: defaultdict[Category, set[int]] = defaultdict(set)
    base = context.settings["base_currency_id"]
    for account, row in context.accounts.items():
      if row["postable"] and not row["inactive"] and row["commodity_id"] == base:
        by_kind[row["category"]].add(account)
    self.funds = by_kind["asset"] | by_kind["liability"]
    self.fees = by_kind["expense"] | by_kind["cost"]
    self.categories = self.fees | by_kind["income"]


async def save_methods(graph: Graph, body: PaymentMethods) -> Data:
  context = await catalog.load_book(graph, body.book)
  mappings = list(context.nodes[body.book].tagged(METHOD))
  existing = {name: link.to_block_id for name, link in mappings}
  changed = {
    key: account for key, account in body.methods.items() if account != existing.get(key)
  }
  if not set(changed.values()) <= _BillAccounts(context).funds | {None}:
    fail("methods", "支付方式必须对应本账簿可记账的本位币资产或负债科目")
  removals = [row_id(link) for name, link in mappings if name in changed]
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
      fallback = (
        f"建设银行储蓄卡({group.counterpart[-5:-1]})"
        if group.counterpart.startswith("建行账户(")
        else ""
      )
      fund(group.counterpart, -amount, fallback=fallback)
  elif group.bank and group.primary[0].row.source == "ccb":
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


def _category(
  body: Preview, item: Item, detail: BillRow | None, amount: Decimal
) -> int | None:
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


def _classify(
  group: Group, body: Preview, move: Movement
) -> list[tuple[int, Decimal, str]] | str:
  """Use the same category and fee lines to propose and to review a voucher."""
  lines = []
  for item, amount in move.categories:
    detail = group.detail_for(item)
    account = _category(body, item, detail, amount)
    if not account:
      return f"账单行 {item.id} 缺少分类"
    lines.append((account, amount, (detail or item.row).name[:250]))
  if move.fee:
    if not body.fee_account:
      return "缺少手续费分类"
    lines.append((body.fee_account, move.fee, "支付手续费"))
  return lines


def _entry(
  group: Group, body: Preview, context: catalog.BookContext, move: Movement
) -> tuple[Data | None, str]:
  categories = _classify(group, body, move)
  if isinstance(categories, str):
    return None, categories
  lines = [
    _line(account, value) for account, value in sorted(move.funding.items()) if value
  ]
  lines.extend(_line(*category) for category in categories)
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
  references: set[str]
  documents: dict[int, Data]

  def owners_of(self, ids: set[int]) -> set[int]:
    return {owner for identity in ids for owner in self.owners.get(identity, ())}


async def _existing(graph: Graph, documents: dict[int, Data]) -> Existing:
  reversals, attached = await graph.targets(documents.keys(), "reverses", "evidence")
  reversed_ids = {
    identity
    for owner, targets in reversals.items()
    if documents[owner]["state"] == "posted"
    for identity in (owner, *targets)
  }
  live = {
    identity: doc
    for identity, doc in documents.items()
    if doc["state"] != "void" and identity not in reversed_ids
  }
  evidence = {tx: set(items) for tx, items in attached.items() if tx in live}
  owners: defaultdict[int, set[int]] = defaultdict(set)
  for owner, items in evidence.items():
    for item in items:
      owners[item].add(owner)
  return Existing(
    evidence,
    owners,
    {doc["reference"] for doc in live.values() if doc.get("reference")},
    live,
  )


class _Decisions:
  """Apply this review's changes to saved evidence. Restoring keeps funding."""

  def __init__(self, book: Node, body: Preview):
    restore = set(body.restore)
    self.saved_ignored = set(book.targets("bill_ignore"))
    self.omitted = (self.saved_ignored - restore) | set(body.ignore)
    self.independent = (set(book.targets("bill_independent")) - restore) | set(
      body.independent
    )
    self.links = {
      (link.content, link.to_block_id): row_id(link)
      for link in book.links
      if link.content in (edge("bill_ignore"), edge("bill_independent"))
      or link.content.startswith((edge(MATCH), edge(DISTINCT)))
    }
    self.funding = dict(book.tagged(FUNDING))

    def pairs(prefix: str) -> list[tuple[int, int, int]]:
      return [
        (int(label.removeprefix(edge(prefix))), target, relation)
        for (label, target), relation in self.links.items()
        if label.startswith(edge(prefix))
      ]

    self.saved_matches = {(a, b): link for a, b, link in pairs(MATCH)}
    self.requested = _match_pairs(body)
    removed = _match_restore(set(self.saved_matches), restore)
    self.matches = self.requested | {
      (a, b) for a, b in self.saved_matches if a not in body.matches and a not in removed
    }
    self.distinct: defaultdict[int, set[int]] = defaultdict(set)
    separate = pairs(DISTINCT)
    for a, b, _ in separate:
      if restore.isdisjoint((a, b)):
        self.distinct[a].add(b)
        self.distinct[b].add(a)

    # Either endpoint can restore a pair, including a link outside this view.
    self.restored: defaultdict[int, set[int]] = defaultdict(set)
    for (_, target), link in self.links.items():
      if target in restore:
        self.restored[target].add(link)
    for source, _, link in separate:
      if source in restore:
        self.restored[source].add(link)


def _counts_as(row: Data, filtering: str) -> bool:
  return (
    filtering == "all"
    or filtering == row["status"]
    or (filtering == "inferred" and bool(row["inferred"]))
    or (filtering == "suspected" and bool(row["duplicates"]))
    or (filtering == "unposted" and row["status"] not in {"posted", "ignored", "excluded"})
  )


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


def _difference(  # noqa: PLR0913
  group: Group,
  actual: dict[int, Decimal],
  accounts: _BillAccounts,
  args: Preview,
  move: Movement,
  baseline: Data | None,
) -> Data:
  def amounts(net: dict[int, Decimal], allowed: set[int]) -> dict[int, Decimal]:
    return {
      account: value for account, value in net.items() if value and account in allowed
    }

  expected = {account: value for account, value in move.funding.items() if value}
  funds = amounts(actual, accounts.funds)
  difference = (
    {"expected_funds": expected, "actual_funds": funds} if expected != funds else {}
  )
  recorded = amounts(actual, accounts.categories)
  lines = _classify(group, args, move)
  if isinstance(lines, str):
    categories = (
      amounts(_net(baseline), accounts.categories) if baseline is not None else None
    )
  else:
    expected_categories: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
    for account, amount, _ in lines:
      expected_categories[account] += amount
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
    details={key: detail for key, detail in group.details.items() if key in primary},
  )


class _Claim:
  """How an existing voucher owns its part of a payment, before account assignment."""

  def __init__(self, group: Group, existing: Existing, omitted: set[int]):
    self.group = group
    self.ids = {item.id for item in group.items}
    self.owners = existing.owners_of(self.ids)
    first = group.primary[0]
    transfer = group.bank and first.row.source == "ccb"
    self.shared_bank = (
      group.bank[0].id if len(group.primary) > 1 and group.bank and not transfer else None
    )
    self.omitted = first.id in omitted and not self.owners
    self.ignored = self.omitted or ignored(first.row)
    # Only a primary row or its merchant detail can identify a share.
    # Evidence of the common debit alone claims the entire transaction.
    primary = {item.id for item in group.primary}
    self.unclaimed = primary.copy()
    self.overlap = False
    self.parts: dict[int, Group] = {}
    self.additions: dict[int, list[int]] = {}
    for owner in sorted(self.owners):
      evidence = existing.evidence[owner]
      share = primary & evidence
      share.update(key for key, detail in group.details.items() if detail.id in evidence)
      share = primary if transfer else (share or primary)
      self.overlap |= not share <= self.unclaimed
      self.unclaimed -= share
      part = self.parts[owner] = _slice(group, share)
      self.additions[owner] = sorted({item.id for item in part.items} - evidence)
    self.complete = not (
      self.overlap or self.unclaimed or any(self.additions.values())
    ) and all(existing.documents[owner]["state"] == "posted" for owner in self.owners)


@dataclass
class _Review:
  accounts: _BillAccounts
  methods: dict[str, int]
  funding_accounts: dict[int, int]
  existing: Existing
  decisions: _Decisions
  groups: list[Group]
  suspects: Callable[[set[int]], set[int]]

  def claims(self) -> Iterator[_Claim]:
    return (_Claim(group, self.existing, self.decisions.omitted) for group in self.groups)


def _plan_row(
  claim: _Claim,
  args: Preview,
  review: _Review,
  postings: dict[int, dict[int, Decimal]],
) -> Data:
  group, owners = claim.group, claim.owners
  suspects = review.suspects(claim.ids)
  existing, accounts = review.existing, review.accounts
  items = group.items
  first = group.primary[0]
  unclear_transfer = group.unclear_transfer
  explicit_transfer = args.transfer_accounts.get(first.id) if unclear_transfer else None

  def calculate(part: Group) -> tuple[Movement, list[str]]:
    return movement(part, review.methods, explicit_transfer, review.funding_accounts)

  move, missing = calculate(group)
  reason = group.pending
  if missing and not reason:
    reason = (
      "请用 funding_accounts 逐笔指定资金科目，或用 accounting_bill_map 保存支付方式映射"
    )
  if (
    first.id in review.decisions.independent
    and first.id in review.funding_accounts
    and first.row.transfer
    and not first.row.mixed
    and not missing
  ):
    reason = ""
  if group.bank and first.row.source != "ccb":
    bank_funding = {
      review.funding_accounts.get(item.id) or review.methods.get(item.row.method)
      for item in group.bank
    }
    if len(bank_funding) != 1 or any(
      item.id in review.funding_accounts
      and review.funding_accounts[item.id] not in bank_funding
      for item in group.primary
    ):
      reason = "逐笔资金科目与对应银行流水的科目不一致，请核对映射"
  if unclear_transfer and not missing and (explicit_transfer or first.id in args.overrides):
    reason = ""
  tx = next(iter(owners)) if len(owners) == 1 else None
  proposal = None
  additions = claim.additions
  differences = {}
  missing_share = False
  inactive = {
    existing.documents[owner]["state"] for owner in owners
  } & INACTIVE_DRAFT_STATES
  if not claim.complete and not inactive:
    for owner, part in claim.parts.items():
      part_move, part_missing = calculate(part)
      if difference := _difference(
        part,
        postings[owner],
        accounts,
        args,
        part_move,
        existing.documents[owner].get(EXPECTED),
      ):
        differences[owner] = difference
      missing_share |= bool(part_missing)
  proposed_group = _slice(group, claim.unclaimed) if owners else group
  source_problem = bool(reason)
  if inactive:
    status = "held" if "held" in inactive else "excluded"
    reason = "已有搁置或排除的凭证，请在凭证复核中恢复后处理"
  elif claim.ignored:
    status = "ignored"
  elif claim.complete:
    status, reason = "posted", ""
  elif suspects:
    status, reason = (
      "pending",
      (
        "疑似重复。核对列出的账单行及凭证，用 matches 指定相同交易，"
        "或用 separate_from 逐对确认不同交易"
      ),
    )
  elif claim.overlap or (
    claim.unclaimed and _reference(proposed_group) in existing.references
  ):
    status, reason = "pending", "已有凭证重复认领资金，请删除重复草稿或冲销重复凭证"
  elif differences or missing_share:
    status = "pending"
    reason = (
      "与已有凭证的资金或分类不一致。请核对差异，修改或删除草稿，或冲销已记账凭证后重新生成"
    )
  elif reason:
    status = "pending"
  elif claim.unclaimed:
    # A subset uses only funding methods already resolved for the whole group.
    remaining = calculate(proposed_group)[0] if owners else move
    proposal, reason = _entry(proposed_group, args, accounts.book, remaining)
    status = "ready" if proposal else "pending"
  elif any(additions.values()):
    status, reason = "link", "已有凭证资金一致，只补原始资料"
  else:
    status = "draft"
  category_only = bool(differences) and all(
    "expected_funds" not in delta for delta in differences.values()
  )
  if status not in {"link", "ready"} and not (
    category_only
    and not (
      missing_share or claim.overlap or suspects or claim.unclaimed or source_problem
    )
  ):
    additions = {}
  if status == "pending" and not suspects and first.row.source == "meituan":
    reason += (
      "。可补导资金流水，用 independent 和 funding_accounts 请求单独入账并复核疑似重复，"
      "或用 ignore 忽略"
    )
  return {
    "date": first.row.day,
    "status": status,
    "reason": reason,
    "voucher": tx,
    "ownership_conflict": claim.overlap,
    "conflicting_vouchers": sorted(owners)
    if status == "pending" and len(owners) > 1
    else [],
    "attach": additions.get(tx, []) if tx is not None and len(group.primary) == 1 else [],
    "shared_attach": additions if len(group.primary) > 1 else {},
    "attachments": {owner: values for owner, values in additions.items() if values},
    "shared_bank": claim.shared_bank,
    "differences": differences,
    "duplicates": [
      {"row": peer, "vouchers": sorted(existing.owners.get(peer, ()))}
      for peer in sorted(suspects)
    ],
    "vouchers": sorted(owners),
    "confirmed_independent": first.id in review.decisions.independent and len(items) == 1,
    "confirmed_ignore": claim.omitted,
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
        "status": item.latest_status,
        "status_file": item.status_file,
      }
      for item in items
    ],
  }


def _window(body: PreviewBody | PostBillsBody) -> tuple[str, str]:
  if body.start and body.end and body.start > body.end:
    fail("start", "起始日期晚于结束日期")
  return body.start.isoformat() if body.start else "", (body.end or date.max).isoformat()


async def _review(
  graph: Graph, context: catalog.BookContext, body: Preview, selected: set[int]
) -> _Review:
  base = context.nodes[context.settings["base_currency_id"]].block
  if content(base)["code"] != "CNY":
    fail("book", "个人账单要求人民币本位币账簿")
  start, end = _window(body)
  accounts = _BillAccounts(context)
  classifications = {
    *body.overrides.values(),
    *(rule.account for rule in body.rules),
    body.default_expense,
    body.default_income,
  }
  if not classifications <= accounts.categories | {None}:
    fail("account", "分类必须对应本账簿可记账的本位币收入、成本或费用科目")
  if body.fee_account and body.fee_account not in accounts.fees:
    fail("fee_account", "手续费科目必须是本账簿可记账的本位币成本或费用科目")
  book = context.nodes[body.book]
  methods = {name: link.to_block_id for name, link in book.tagged(METHOD)}
  mappings = {
    name: account for name, account in methods.items() if account in accounts.funds
  }
  funding = {
    *body.transfer_accounts.values(),
    *body.funding_accounts.values(),
    *(rule.funding_account for rule in body.resolutions),
  }
  if not funding <= accounts.funds | {None}:
    fail("transfer_accounts", "转账对方必须是本账簿可记账的人民币资金科目")
  by_id, transactions, coverage = {}, {}, []
  for identity, kind, row in await graph.records(
    body.book, "bill_row", "bill_import", "transaction"
  ):
    if kind == "bill_row":
      by_id[identity] = Item(
        identity,
        BillRow(**{key: row[key] for key in BILL_FIELDS if key in row}),
        str(row.get("latest_status", row["status"])),
        row.get("status_file"),
      )
    elif kind == "transaction":
      transactions[identity] = row
    elif row["bank_account"]:
      coverage.append((row["bank_account"], row["start"], row["end"]))
  existing = await _existing(graph, transactions)
  decisions = _Decisions(book, body)
  independent, omitted = decisions.independent, decisions.omitted
  matches, distinct = decisions.matches, decisions.distinct
  funding_accounts = {
    int(identity): link.to_block_id
    for identity, link in decisions.funding.items()
    if link.to_block_id in accounts.funds
  } | body.funding_accounts

  def groups_for_review() -> list[Group]:
    return reconcile(
      list(by_id.values()),
      mappings,
      coverage,
      independent=independent,
      omitted=omitted,
      matches=explicit_groups,
      distinct=distinct,
    )

  named = {*body.independent, *body.ignore, *body.restore, *body.funding_accounts}
  if named - by_id.keys() or set(body.ignore) & existing.owners.keys():
    fail("rows", "只可处置本账簿的行，忽略前须删除草稿或冲销已有凭证")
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
    undecided = by_id.keys() - independent - omitted - existing.owners.keys()
    pending = (
      item for group in groups_for_review() if group.pending for item in group.primary
    )
    for item in pending:
      if item.id not in undecided:
        continue
      rule = next((r for r in body.resolutions if r.matches(item.row, None)), None)
      if rule:
        (independent if rule.decision == "independent" else omitted).add(item.id)
        if rule.funding_account is not None:
          funding_accounts.setdefault(item.id, rule.funding_account)
  if any(i not in by_id or by_id[i].row.source != "ccb" for i in body.transfer_accounts):
    fail("rows", "指定独立交易或转账对方时必须使用本账簿的银行行 ID")
  # Index only the dates and signed amounts that can prompt a duplicate review.
  checking = independent | body.separate_from.keys()
  orders = {
    item.id
    for item in by_id.values()
    if item.row.source == "meituan"
    and item.row.method != "美团月付"
    and not ignored(item.row)
  }
  watched = {
    (item.row.day, flow(item.row))
    for i in orders | checking
    if (item := by_id.get(i)) and not ignored(item.row)
  }
  sides: defaultdict[tuple[str, Decimal, bool], set[int]] = defaultdict(set)
  opposite: defaultdict[int, set[int]] = defaultdict(set)
  by_fund: defaultdict[tuple[str, Decimal, str | int], set[int]] = defaultdict(set)
  funds: defaultdict[int, list[set[int]]] = defaultdict(list)
  if watched:
    for identity, item in by_id.items():
      row = item.row
      if ignored(row) or (amount := (row.day, flow(row))) not in watched:
        continue
      if orders and (row.source != "meituan" or identity in orders):
        merchant = identity in orders
        sides[*amount, merchant].add(identity)
        opposite[identity] = sides[*amount, not merchant]
      if not checking:
        continue
      if row.bank_account:
        funds[identity].append(by_fund[*amount, f"建设银行/{row.bank_account[-4:]}"])
      elif (card := CARD.fullmatch(row.method)) and card[3]:
        funds[identity].append(by_fund[*amount, f"{card[1]}/{card[3]}"])
      if account := funding_accounts.get(identity) or mappings.get(row.method):
        funds[identity].append(by_fund[*amount, account])
      for members in funds.get(identity, ()):
        members.add(identity)

  for identity, peers in body.separate_from.items():
    possible = opposite[identity].union(*funds[identity])
    if not peers or identity in peers or not possible.issuperset(peers):
      fail(
        "separate_from", "指定行必须是同日同额的美团与资金流水，或同资金账户的疑似重复行"
      )
    distinct[identity].update(peers)
    for peer in peers:
      distinct[peer].add(identity)
  if any(peer in distinct.get(identity, ()) for identity, peer in matches):
    fail("separate_from", "同一对行不能同时指定为同一交易和不同交易")
  reconciled = groups_for_review()
  standalone = {group.primary[0].id for group in reconciled if len(group.items) == 1}
  checked_orders = orders & (standalone | independent)
  standalone.update(body.independent)
  owned_orders = existing.owners.keys() & checked_orders
  owned_funds = existing.owners.keys() & independent

  def suspects(ids: set[int]) -> set[int]:
    # A standalone choice needs review. Its counterpart only needs a warning
    # once the choice has claimed a voucher. A grouped order is already matched.
    result = set[int]()
    for identity in ids - omitted:
      peers = opposite.get(identity, set())
      possible = (peers if identity in checked_orders else peers & owned_orders) - ids
      if identity in standalone:
        for members in funds.get(identity, ()):
          possible.update(members if identity in independent else members & owned_funds)
        possible.discard(identity)
      result.update(possible - distinct.get(identity, set()))
    return result - omitted

  groups = [
    group
    for group in reconciled
    if start <= group.primary[0].row.day <= end
    and (not selected or any(item.id in selected for item in group.items))
  ]
  return _Review(
    accounts, mappings, funding_accounts, existing, decisions, groups, suspects
  )


@dataclass
class Plan:
  review: _Review
  rows: list[Data]
  total: int
  token: str
  summary: Data | None


async def plan(graph: Graph, body: Preview, *, batch_size: int | None = None) -> Plan:
  context = await catalog.load_book(graph, body.book)
  review = await _review(graph, context, body, set(body.rows))
  existing = review.existing
  checking = (
    {owner for claim in review.claims() if not claim.complete for owner in claim.owners}
    if existing.owners
    else set()
  )
  postings = {
    owner: _net(existing.documents[owner][ACTUAL])
    for owner in checking
    if ACTUAL in existing.documents[owner]
  }
  for batch in batches(sorted(checking - postings.keys())):
    (linked,) = await graph.targets(batch, "posting")
    lines = await graph.postings(linked, dimensions=False)
    postings.update({tx: _net_by_account(lines.get(tx, [])) for tx in batch})

  # Preserve the canonical {"args":...,"rows":[...]} review token. Hash every
  # row before filtering, retaining duplicate evidence only on a requested page.
  args = body.model_dump(mode="json", exclude={"token", "batch_size", "post"})
  digest = hashlib.sha256(b'{"args":' + encoded(args).encode() + b',"rows":[')
  total = 0

  def matching_rows() -> Iterator[Data]:
    nonlocal total
    for index, claim in enumerate(review.claims()):
      row = _plan_row(claim, body, review, postings)
      if index:
        digest.update(b",")
      digest.update(encoded(row).encode())
      if _counts_as(row, body.status):
        total += 1
        if not body.detail:
          del row["duplicates"]
        yield row

  # Exhaust every scan so the receipt covers all rows. Keep one additional
  # action to decide whether another batch is available.
  summary = None
  if body.detail:
    page = [
      row
      for i, row in enumerate(matching_rows())
      if body.offset <= i < body.offset + body.limit
    ]
  elif batch_size is not None:
    decisions = review.decisions
    actionable = (
      row
      for row in matching_rows()
      if row["status"] == "ready"
      or row["attachments"]
      or (row["confirmed_ignore"] and row["items"][0]["id"] not in decisions.saved_ignored)
      or any(item["id"] in decisions.restored for item in row["items"])
    )
    page = [row for i, row in enumerate(actionable) if i <= batch_size]
  else:
    summary = _summarize(matching_rows(), body.group_by, body.offset)
    page = []
  digest.update(b"]}")
  return Plan(review, page, total, digest.hexdigest(), summary)


type _Groups = dict[str, tuple[int, Decimal]]


def _summarize(rows: Iterable[Data], by: str, offset: int) -> Data:
  statuses: _Groups = {}
  reasons: _Groups = {}
  subjects: _Groups = {}

  def add(target: _Groups, key: str, value: Decimal) -> None:
    count, amount = target.get(key, (0, ZERO))
    target[key] = (count + 1, amount + value)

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

  def top(values: _Groups, limit: int, start: int = 0) -> Data:
    ordered = sorted(values.items(), key=lambda item: (-item[1][0], item[0]))
    tail = ordered[start + limit :]
    return {
      "groups": [
        {"key": key, "count": count, "amount": str(amount)}
        for key, (count, amount) in ordered[start : start + limit]
      ],
      "total_groups": len(ordered),
      "other_count": sum(count for _, (count, _) in tail),
      "other_amount": str(sum((amount for _, (_, amount) in tail), ZERO)),
    }

  return {
    "inferred": inferred,
    "statuses": top(statuses, 9),
    "pending_reasons": top(reasons, 12),
    "by": by,
    "subjects": top(subjects, 12, offset),
  }


async def preview(graph: Graph, body: Preview) -> Data:
  result = await plan(graph, body)
  if body.detail:
    return {
      "rows": result.rows,
      "token": result.token,
      "total": result.total,
      "methods": result.review.methods,
    }
  return {"total": result.total, "summary": result.summary, "token": result.token}


async def generate(graph: Graph, body: Generate) -> Data:
  result = await plan(graph, body, batch_size=body.batch_size)
  if result.token != body.token:
    fail("token", "预览内容已变，请重新预览", 409)
  review = result.review
  context, decisions = review.accounts.book, review.decisions
  if body.detail:
    page = result.rows
    included = {item["id"] for row in page for item in row["items"]}
  else:
    page = result.rows[: body.batch_size]
    included = {item.id for group in review.groups for item in group.items}
  recorded = []
  batch = journal.PostingBatch(context)
  links = []
  replaced = {
    link for key in decisions.restored.keys() & included for link in decisions.restored[key]
  }
  restored = _match_restore(set(decisions.saved_matches), set(body.restore) & included)
  for pair, relation in decisions.saved_matches.items():
    bank, _ = pair
    if bank in restored or (
      bank in included and bank in body.matches and pair not in decisions.requested
    ):
      replaced.add(relation)

  def confirm(label: str, target: int) -> None:
    previous = decisions.links.get((edge(label), target))
    if previous is None or previous in replaced:
      links.append((body.book, target, label))

  for source, target in sorted(decisions.requested):
    if source in included or target in included:
      confirm(f"{MATCH}{source}", target)
  for source, peers in body.separate_from.items():
    for target in peers:
      if source in included or target in included:
        confirm(f"{DISTINCT}{source}", target)
  linked = set()
  for row in page:
    identity = row["items"][0]["id"]
    if row["confirmed_independent"] and row["status"] in {"ready", "draft", "posted"}:
      confirm("bill_independent", identity)
    if row["confirmed_ignore"] and row["status"] == "ignored":
      confirm("bill_ignore", identity)
    for owner, evidence in row["attachments"].items():
      links.extend((owner, item, "evidence") for item in evidence)
      linked.add(owner)
      header = review.existing.documents[owner]
      names = [
        item["name"]
        for item in row["items"]
        if item["id"] in evidence
        and item["name"]
        and item["source"] != "ccb"
        and item["name"] not in header["memo"]
      ]
      if names:
        batch.updates[owner] = header
        header["memo"] = "；".join(filter(None, [header["memo"], *dict.fromkeys(names)]))[
          :4000
        ]
    if row["status"] == "ready":
      for identity in row["proposal"]["evidence"]:
        target = review.funding_accounts.get(identity)
        previous = decisions.funding.get(str(identity))
        if target and (previous is None or target != previous.to_block_id):
          if previous is not None:
            replaced.add(row_id(previous))
          links.append((body.book, target, f"{FUNDING}{identity}"))
      voucher = Voucher.model_validate(row["proposal"])
      doc = journal.prepare_voucher(context, voucher, "normal", set(), None)
      issues = journal.check_entry(context, doc, period_for(doc["date"]))
      if issues:
        fail("voucher", "账单生成的分录无效", issues=issues)
      remember_entries(doc)
      if body.post:
        batch.record(doc)
      recorded.append(doc)
  if replaced:
    await graph.uow.relations.delete_many(replaced)
  await batch.save(graph, recorded, links=links)
  new = [{"id": doc["id"], "evidence": doc["evidence"]} for doc in recorded]
  if body.detail:
    return {"drafts": new, "linked": sorted(linked)} | (
      {"posted": len(new)} if body.post else {}
    )
  more = len(result.rows) > body.batch_size
  next_token = (await plan(graph, body, batch_size=0)).token if more else None
  return {
    "generated": len(new),
    "linked": len(linked),
    "posted": len(new) if body.post else 0,
    "next_token": next_token,
  }


async def require_unclaimed(
  graph: Graph,
  context: catalog.BookContext,
  references: dict[int, list[int]],
  *,
  proposing: bool = False,
) -> None:
  evidence = {
    tx: {
      i
      for i in ids
      if i not in context.nodes or context.nodes[i].block.resolver == resolver("bill_row")
    }
    for tx, ids in references.items()
  }
  requested = set().union(*evidence.values())
  # Keep the same first conflict when multiple references are already in use.
  selected = {i for i in sorted(requested) if i in context.nodes}
  remaining = await graph.uow.blocks.metadata(sorted(requested - context.nodes.keys()))
  selected.update(
    key for key, row in remaining.items() if row.resolver == resolver("bill_row")
  )
  if not selected:
    return
  review = await _review(graph, context, Preview(book=context.settings["id"]), selected)
  existing = review.existing
  claims = list(review.claims())
  shared = {
    claim.shared_bank: claim.owners
    for claim in claims
    if claim.shared_bank and not claim.overlap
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
  for claim in claims:
    owners, ids = claim.owners, claim.ids
    suspects = review.suspects(ids)
    if (
      claim.overlap
      or ((owners or proposing) and existing.owners_of(suspects) - owners)
      or (
        suspects
        and not (claim.ignored or claim.complete)
        and len(ids) == 1
        and claim.group.primary[0].row.source == "meituan"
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
  start, end = _window(body)
  candidates = {}
  skipped = []
  for identity, _, row in await graph.records(body.book, "transaction"):
    if (
      not (row.get("reference") or "").startswith("bill:")
      or not start <= row["date"] <= end
    ):
      continue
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
