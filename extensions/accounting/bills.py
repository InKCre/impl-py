"""Import bill evidence and turn a reviewed reconciliation into draft vouchers."""

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from datetime import date
from fractions import Fraction
from decimal import Decimal
import hashlib
from typing import Annotated, Literal

from pydantic import Field, model_validator

from inkcre_core.business.info_base.files import FileError, read_file

from . import catalog, journal
from .bill_formats import BillError, BillRow, CARD, ZERO, parse_statement
from .bill_matching import Group, Item, flow, ignored, reconcile
from .domain import ID, Input, Name, Voucher, fail, period_for
from .graph import Data, Graph, batches, content, edge, encoded, resolver, row_id
from .monthly import accepts_postings

METHOD = "bill_method:"
BILL_FIELDS = tuple(field.name for field in fields(BillRow))
PageStatus = Literal[
  "unposted", "all", "pending", "ready", "draft", "posted", "ignored", "link"
]


class BillBook(Input):
  book: ID


class ImportBill(BillBook):
  file: ID


class PaymentMethods(BillBook):
  methods: Annotated[dict[Name, ID | None], Field(max_length=200)]


class Rule(Input):
  account: ID
  source: Literal["wechat", "alipay", "meituan", "ccb"] | None = None
  kind: Name | None = None
  party_contains: Name | None = None
  title_contains: Name | None = None

  @model_validator(mode="after")
  def require_condition(self):
    if all(value is None for key, value in self.model_dump().items() if key != "account"):
      raise ValueError("Supply a condition, or use default_expense/default_income")
    return self

  def matches(self, row: BillRow, detail: BillRow | None) -> bool:
    evidence = (row,) if detail is None else (row, detail)
    return (
      (self.source is None or self.source == row.source)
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


class Preview(BillBook):
  start: date | None = None
  end: date | None = None
  status: PageStatus = "unposted"
  rows: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  offset: Annotated[int, Field(ge=0)] = 0
  limit: Annotated[int, Field(ge=1, le=60)] = 30
  rules: Annotated[list[Rule], Field(max_length=100)] = Field(default_factory=list)
  overrides: Annotated[dict[int, ID], Field(max_length=200)] = Field(default_factory=dict)
  default_expense: ID | None = None
  default_income: ID | None = None
  fee_account: ID | None = None


class Generate(Preview):
  token: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


async def import_bill(graph: Graph, body: ImportBill) -> Data:
  methods = await graph.uow.relations.get_outgoing_many(
    (body.book,), content_prefix=edge(METHOD)
  )
  mapped = {relation.content.removeprefix(edge(METHOD)) for relation in methods}

  def report(receipt: Data, added: int, duplicates: int, status_changes: int) -> Data:
    return {
      **receipt,
      "file": body.file,
      "added": added,
      "duplicates": duplicates,
      "changed_status": status_changes,
      "unmapped": sorted(set(receipt["methods"]) - mapped - {"微信支付", "支付宝支付"}),
    }

  linked = await graph.uow.blocks.get_incoming_blocks(
    body.file, edge("bill_file"), resolvers=(resolver("bill_import"),)
  )
  existing = await graph.nodes(row_id(row) for row in linked)
  for node in existing.values():
    if body.book in node.targets("book"):
      receipt = content(node.block)
      return report(receipt, 0, receipt["count"], 0)

  block = await graph.uow.blocks.get(body.file)
  if block is None:
    fail("file", "找不到 Core 文件块", 404)
  try:
    statement = await asyncio.to_thread(parse_statement, await read_file(graph.uow, block))
  except (FileError, BillError) as error:
    fail("file", str(error), file=body.file)
  current = {
    data["key"]: block
    for block in await graph.children(body.book, "bill_row")
    if (data := content(block))
  }
  rows = []
  provenance = []
  status_changes = 0
  for row in statement.rows:
    previous = current.get(row.key)
    if previous is None:
      rows.append(row)
    else:
      old = content(previous)
      if any(
        old[field] != getattr(row, field)
        for field in (
          "at",
          "amount",
          "direction",
          "kind",
          "method",
          "transfer",
          "fee",
          "mixed",
        )
      ):
        fail(
          "file",
          "相同交易编号的资金字段与已导入的行冲突",
          file=body.file,
          number=row.number,
        )
      status_changes += old["status"] != row.status
      provenance.append((row_id(previous), body.file, "bill_file"))

  receipt = {
    "source": statement.source,
    "count": len(statement.rows),
    "bank_account": statement.bank_account,
    "start": statement.start,
    "end": statement.end,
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
  blocks = await graph.add_blocks(
    [
      ("bill_import", receipt),
      *[("bill_row", {**asdict(row), "key": row.key}) for row in rows],
    ]
  )
  receipt_id = row_id(blocks[0])
  links = [(receipt_id, body.book, "book"), (receipt_id, body.file, "bill_file")]
  for created in blocks[1:]:
    links += [
      (row_id(created), body.book, "book"),
      (row_id(created), body.file, "bill_file"),
    ]
  await graph.links([*links, *provenance])
  return report(receipt, len(rows), len(provenance), status_changes)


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


def movement(group: Group, methods: dict[str, int]) -> tuple[Movement, list[str]]:
  funding: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
  categories = []
  missing = set()
  fee_total = ZERO

  def fund(method: str, amount: Decimal, *, fallback: str = "") -> None:
    account = methods.get(method) or methods.get(fallback)
    if account is None:
      missing.add(method or "未知资金来源")
    else:
      funding[account] += amount

  if group.bank and group.primary[0].row.source == "ccb":
    for item in [*group.primary, *group.bank]:
      fund(item.row.method, flow(item.row))
  else:
    bank = group.bank[0].row if group.bank else None
    for item in group.primary:
      row = item.row
      detail = group.detail_for(item)
      amount = flow(row)
      if bank:
        fallback = row.method if CARD.fullmatch(row.method) else ""
        fund(bank.method, amount, fallback=fallback)
      else:
        fund(row.method, amount)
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


async def _existing(graph: Graph, book: int) -> Existing:
  documents = {
    row_id(block): content(block) for block in await graph.children(book, "transaction")
  }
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
  )


@dataclass
class Plan:
  rows: list[Data]
  token: str
  total: int
  methods: dict[str, int]


def _counts_as(status: str, filtering: str) -> bool:
  return (
    filtering == "all"
    or filtering == status
    or (filtering == "unposted" and status not in {"posted", "ignored"})
  )


def _pending_reason(group: Group, missing: list[str]) -> str:
  if group.pending:
    return group.pending
  if missing:
    return "缺少支付方式与科目的对应"
  return ""


def _net_by_account(entries: list[Data]) -> dict[int, Decimal]:
  result: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
  for line in entries:
    amount = Fraction(line["base_value"])
    # Bill amounts are cents. Non-cent postings cannot be silently matched.
    scaled = amount * 100
    if scaled.denominator != 1:
      return {}
    value = Decimal(scaled.numerator).scaleb(-2)
    result[line["account_id"]] += value if line["side"] == "debit" else -value
  return dict(result)


def _funds_agree(
  context: catalog.BookContext, entries: list[Data], funding: dict[int, Decimal]
) -> bool:
  actual = {
    account: value
    for account, value in _net_by_account(entries).items()
    if value and _eligible(context, account, {"asset", "liability"})
  }
  return bool(actual) and actual == {
    account: value for account, value in funding.items() if value
  }


def _plan_row(  # noqa: PLR0913
  group: Group,
  args: Preview,
  context: catalog.BookContext,
  mappings: dict[str, int],
  existing: Existing,
  postings: dict[int, list[Data]],
) -> Data:
  items = group.items
  ids = {item.id for item in items}
  owners = set().union(*(existing.owners.get(item.id, set()) for item in items))
  move, missing = movement(group, mappings)
  reason = _pending_reason(group, missing)
  tx = next(iter(owners)) if len(owners) == 1 else None
  proposal = None
  attach = []
  if ignored(group.primary[0].row):
    status = "ignored"
  elif len(owners) > 1 or (not owners and _reference(group) in existing.references):
    status, reason = "pending", "同一资金流水已有不同凭证或来源编号冲突，请先复核"
  elif tx is not None:
    attach = sorted(ids - existing.evidence[tx])
    if not attach:
      status = existing.states[tx]
      reason = ""
    elif reason or not _funds_agree(context, postings.get(tx, []), move.funding):
      status, reason = "pending", "新增来源与已有凭证的资金分录无法核对"
    else:
      status, reason = "link", "已有凭证金额一致，只补原始资料"
  elif reason:
    status = "pending"
  else:
    proposal, reason = _entry(group, args, context, move)
    status = "ready" if proposal else "pending"
  return {
    "date": group.primary[0].row.day,
    "status": status,
    "reason": reason,
    "voucher": tx,
    "conflicting_vouchers": sorted(owners) if len(owners) > 1 else [],
    "attach": attach if status == "link" else [],
    "proposal": proposal,
    "inferred": sorted(group.inferred),
    "unmapped": missing if status == "pending" else [],
    "items": [
      {
        "id": item.id,
        "source": item.row.source,
        "at": item.row.at,
        "kind": item.row.kind,
        "name": item.row.name[:250],
        "party": item.row.party[:160],
        "amount": item.row.amount,
        "direction": item.row.direction,
        "method": item.row.method,
        "status": item.row.status,
      }
      for item in items
    ],
  }


async def plan(graph: Graph, body: Preview) -> tuple[Plan, catalog.BookContext]:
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
  items = [
    Item(row_id(block), BillRow(**{key: row[key] for key in BILL_FIELDS}))
    for block in await graph.children(body.book, "bill_row")
    if (row := content(block))
  ]
  coverage = [
    (row["bank_account"], row["start"], row["end"])
    for block in await graph.children(body.book, "bill_import")
    if (row := content(block))["bank_account"]
  ]
  existing = await _existing(graph, body.book)
  selected = set(body.rows)
  start = body.start.isoformat() if body.start else ""
  end = body.end.isoformat() if body.end else "9999-12-31"
  groups = [
    group
    for group in reconcile(items, mappings, coverage)
    if start <= group.primary[0].row.day <= end
    and (not selected or any(item.id in selected for item in group.items))
  ]
  checking = set()
  for group in groups:
    ids = {item.id for item in group.items}
    owners = set().union(*(existing.owners.get(identity, set()) for identity in ids))
    if len(owners) == 1:
      (tx,) = owners
      if ids - existing.evidence[tx]:
        checking.add(tx)
  postings = {}
  for batch in batches(sorted(checking)):
    postings.update(await graph.postings(batch, dimensions=False))

  rows = [_plan_row(group, body, context, mappings, existing, postings) for group in groups]
  filtered = [row for row in rows if _counts_as(row["status"], body.status)]
  page = filtered[body.offset : body.offset + body.limit]
  payload = encoded({"book": body.book, "rows": page})
  return Plan(
    page, hashlib.sha256(payload.encode()).hexdigest(), len(filtered), mappings
  ), context


async def preview(graph: Graph, body: Preview) -> Data:
  result, _ = await plan(graph, body)
  return asdict(result)


async def generate(graph: Graph, body: Generate) -> Data:
  result, context = await plan(graph, body)
  if result.token != body.token:
    fail("token", "预览内容已变，请重新预览", 409)
  recorded = []
  links = []
  for row in result.rows:
    if row["status"] == "link":
      links.extend((row["voucher"], item, "evidence") for item in row["attach"])
    if row["status"] == "ready":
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
  await graph.links(links)
  await graph.append_postings(entries)
  return {
    "drafts": new,
    "linked": sorted({row["voucher"] for row in result.rows if row["attach"]}),
  }
