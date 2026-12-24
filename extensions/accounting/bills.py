"""Import bill evidence and turn a reviewed reconciliation into draft vouchers."""

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from datetime import date
from fractions import Fraction
from decimal import Decimal
import hashlib
import re
from typing import Annotated, Literal, cast

from pydantic import Field, model_validator

from inkcre_core.business.info_base.files import FileError, read_file

from . import catalog, journal
from .bill_formats import BillError, BillRow, CARD, ZERO, parse_statement
from .bill_matching import (
  Group,
  Item,
  bank_accounts,
  bank_counterparts,
  flow,
  ignored,
  manual_match,
  reconcile,
)
from .domain import ID, Input, Name, Voucher, fail, period_for
from .graph import Data, Graph, batches, content, edge, encoded, resolver, row_id
from .monthly import accepts_postings

METHOD = "bill_method:"
FUNDING = "bill_funding:"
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


class Condition(Input):
  source: Literal["wechat", "alipay", "meituan", "ccb"] | None = None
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


class Preview(BillBook):
  start: date | None = None
  end: date | None = None
  status: PageStatus = "unposted"
  detail: bool = False
  group_by: Literal["party", "name"] = "party"
  rows: Annotated[list[ID], Field(max_length=200)] = Field(default_factory=list)
  offset: Annotated[int, Field(ge=0)] = 0
  limit: Annotated[int, Field(ge=1, le=60)] = 30
  rules: Annotated[list[Rule], Field(max_length=100)] = Field(default_factory=list)
  overrides: Annotated[dict[int, ID], Field(max_length=200)] = Field(default_factory=dict)
  matches: Annotated[dict[int, ID], Field(max_length=200)] = Field(default_factory=dict)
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


class Generate(Preview):
  token: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class PostBills(BillBook):
  start: date | None = None
  end: date | None = None
  vouchers: Annotated[list[ID], Field(max_length=500)] = Field(default_factory=list)
  limit: Annotated[int, Field(ge=1, le=500)] = 300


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
  refreshed = []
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
      status_changes += old.get("latest_status", old["status"]) != row.status
      if statement.exported_at and statement.exported_at > old.get("exported_at", ""):
        previous.content = encoded(
          {
            **old,
            "latest_status": row.status,
            "exported_at": statement.exported_at,
            "status_file": body.file,
          }
        )
        refreshed.append(previous)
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
      *[
        (
          "bill_row",
          {
            **asdict(row),
            "key": row.key,
            "exported_at": statement.exported_at,
            "status_file": body.file,
          },
        )
        for row in rows
      ],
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
  for batch in batches(refreshed):
    await graph.uow.blocks.save_many(batch)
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
    for item in group.primary:
      row = item.row
      detail = group.detail_for(item)
      amount = flow(row)
      if bank:
        fallback = row.method if CARD.fullmatch(row.method) else ""
        fund(bank.method, amount, fallback=fallback, identity=group.bank[0].id)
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
  shared: dict[int, set[int]]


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
  shared: defaultdict[int, set[int]] = defaultdict(set)
  for link in await graph.outgoing(live, "bill_shared_bank"):
    if link.to_ in evidence[link.from_]:
      shared[link.to_].add(link.from_)
  return Existing(
    evidence,
    owners,
    {identity: doc["state"] for identity, doc in live.items()},
    {doc["reference"]: identity for identity, doc in live.items() if doc.get("reference")},
    shared,
  )


@dataclass
class Plan:
  rows: list[Data]
  token: str
  total: int
  methods: dict[str, int]
  summary: Data
  funding_accounts: dict[int, int]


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
    return (
      "请用 funding_accounts 逐笔指定资金科目，或用 accounting_bill_map 保存支付方式映射"
    )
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


def _shared_combined(  # noqa: PLR0913
  group: Group,
  existing: Existing,
  context: catalog.BookContext,
  mappings: dict[str, int],
  postings: dict[int, list[Data]],
  movement_total: Movement,
) -> dict[int, list[int]]:
  if "合并扣款" not in group.inferred or len(group.primary) < 2 or len(group.bank) != 1:
    return {}
  (bank,) = group.bank
  allocation = {}
  funds: defaultdict[int, Decimal] = defaultdict(lambda: ZERO)
  for item in group.primary:
    owners = existing.owners.get(item.id, set())
    if len(owners) != 1:
      return {}
    (owner,) = owners
    if owner in allocation:
      return {}
    single, missing = movement(Group([item]), mappings)
    if missing or not _funds_agree(context, postings.get(owner, []), single.funding):
      return {}
    for account, amount in single.funding.items():
      funds[account] += amount
    allocation[owner] = [bank.id]
  if (
    existing.owners.get(bank.id, set()) - allocation.keys()
    or dict(funds) != movement_total.funding
  ):
    return {}
  return {
    owner: ids
    for owner, ids in allocation.items()
    if bank.id not in existing.evidence[owner]
  }


def _plan_row(  # noqa: PLR0913
  group: Group,
  args: Preview,
  context: catalog.BookContext,
  mappings: dict[str, int],
  existing: Existing,
  postings: dict[int, list[Data]],
  display: dict[int, tuple[str, int | None]],
  funding_accounts: dict[int, int],
  omitted: set[int],
  independent: set[int],
) -> Data:
  items = group.items
  ids = {item.id for item in items}
  owners = set().union(*(existing.owners.get(item.id, set()) for item in items))
  first = group.primary[0]
  bank_transfer = first.row.source == "ccb" and not group.bank and len(group.primary) == 1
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
  if group.bank and first.row.source != "ccb":
    bank_account = funding_accounts.get(group.bank[0].id) or mappings.get(
      group.bank[0].row.method
    )
    if any(
      funding_accounts.get(item.id, bank_account) != bank_account for item in group.primary
    ):
      reason = "逐笔资金科目与对应银行流水的科目不一致，请核对映射"
  if bank_transfer and not group.counterpart and not missing:
    if group.unclear_transfer and (explicit_transfer or first.id in args.overrides):
      reason = ""
  tx = next(iter(owners)) if len(owners) == 1 else None
  proposal = None
  attach = []
  shared = {}
  if ignored(first.row) or (first.id in omitted and not owners):
    status = "ignored"
  elif (
    len(owners) > 1
    and len(group.bank) == 1
    and (
      existing.shared.get(group.bank[0].id) == owners
      and all(existing.owners.get(item.id, set()) & owners for item in items)
    )
  ):
    status = (
      "posted" if all(existing.states[owner] == "posted" for owner in owners) else "draft"
    )
    reason = "合并扣款的银行流水由这些凭证共同引用"
  elif (
    len(owners) > 1
    and not reason
    and (shared := _shared_combined(group, existing, context, mappings, postings, move))
  ):
    status, reason = "link", "多张凭证的资金分录合计与合并扣款一致，只补共同银行证据"
  elif len(owners) > 1 or (not owners and _reference(group) in existing.references):
    status, reason = (
      "pending",
      "同一资金流水已有不同凭证或来源编号冲突。删除重复草稿，或冲销重复的已记账凭证后重新预览",
    )
  elif tx is not None:
    attach = sorted(ids - existing.evidence[tx])
    check_funds = bool(attach or group.counterpart or explicit_transfer)
    bank_first = bool(
      attach
      and group.bank
      and first.row.source != "ccb"
      and first.id not in existing.evidence[tx]
    )
    if bank_first and "用户指定流水" not in group.inferred:
      status, reason = (
        "pending",
        "银行凭证已有分类，请先核对分类并用 matches 确认平台行，"
        "或用 independent 标为独立交易",
      )
    elif check_funds and (
      reason or not _funds_agree(context, postings.get(tx, []), move.funding)
    ):
      remedy = (
        "删除草稿后重新预览"
        if existing.states[tx] == "draft"
        else "冲销已记账凭证后重新预览"
      )
      status, reason = "pending", f"与已有凭证的资金分录无法核对，请{remedy}"
    elif bank_first and any(
      (account := _category(args, item, group.detail_for(item), amount)) is not None
      and account not in _net_by_account(postings.get(tx, []))
      for item, amount in move.categories
    ):
      remedy = "删除草稿" if existing.states[tx] == "draft" else "冲销已记账凭证"
      status, reason = (
        "pending",
        f"平台明细指定的分类与原银行凭证不同，请{remedy}后重新生成",
      )
    elif (
      not attach
      and group.pending
      and first.row.source == "ccb"
      and not group.unclear_transfer
    ):
      status = "pending"
    elif not attach:
      status = existing.states[tx]
      reason = ""
    else:
      status, reason = "link", "已有凭证金额一致，只补原始资料"
  elif reason:
    status = "pending"
  else:
    proposal, reason = _entry(group, args, context, move)
    status = "ready" if proposal else "pending"
  if status == "pending" and first.row.source == "meituan":
    reason += (
      "。可补导资金流水，用 independent 和 funding_accounts 单独入账，或用 ignore 忽略"
    )
  return {
    "date": group.primary[0].row.day,
    "status": status,
    "reason": reason,
    "voucher": tx,
    "conflicting_vouchers": sorted(owners)
    if status == "pending" and len(owners) > 1
    else [],
    "attach": attach if status == "link" else [],
    "shared_attach": shared,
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
  selected_rows: set[int] | None = None,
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
  by_id = {
    identity: Item(identity, BillRow(**{key: row[key] for key in BILL_FIELDS}))
    for identity, row in records.items()
  }
  display: dict[int, tuple[str, int | None]] = {
    identity: (
      str(row.get("latest_status", row["status"])),
      cast(int | None, row.get("status_file")),
    )
    for identity, row in records.items()
  }
  receipts = [content(block) for block in await graph.children(body.book, "bill_import")]
  coverage = [
    (row["bank_account"], row["start"], row["end"])
    for row in receipts
    if row["bank_account"]
  ]
  platform_coverage = tuple(
    (row["source"], row["start"], row["end"])
    for row in receipts
    if not row["bank_account"] and row["start"]
  )
  existing = await _existing(graph, body.book)
  component = {identity: {identity} for identity in existing.states}
  for owners in existing.shared.values():
    merged = set().union(*(component[owner] for owner in owners))
    for owner in merged:
      component[owner] = merged
  frozen_groups = []
  for owner, group in component.items():
    if owner != min(group):
      continue
    ids = set().union(*(existing.evidence[member] for member in group)) & by_id.keys()
    if len(ids) > 1:
      frozen_groups.append([by_id[identity] for identity in sorted(ids)])
  frozen = tuple(frozen_groups)
  fixed = {item.id for group in frozen for item in group}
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
  if body.resolutions:
    eligible = [
      item
      for group in reconcile(
        list(by_id.values()),
        mappings,
        coverage,
        frozen=frozen,
        independent=independent,
        omitted=omitted,
        platform_coverage=platform_coverage,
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
  if set(body.independent) & fixed:
    fail("independent", "此行已与其它来源归属同一有效凭证，请删除草稿或冲销后再确认")
  manual_ids = [*body.matches, *body.matches.values()]
  if (
    len(set(manual_ids)) != len(manual_ids)
    or set(manual_ids) & (independent | omitted)
    or omitted & independent
  ):
    fail("matches", "同一行不能确认两种归属")
  matches = {}
  for bank, provider in body.matches.items():
    if bank not in by_id or provider not in by_id:
      fail("matches", "指定账单行不属于本账簿")
    if bank in fixed or provider in fixed:
      if existing.owners[bank] & existing.owners[provider]:
        continue
      fail("matches", "账单行已归属有效凭证，请先删除草稿或冲销后再指定")
    if by_id[provider].row.source != "ccb" and bank_counterparts(
      by_id[bank].row, bank_accounts(coverage, mappings), mappings
    ):
      fail("matches", "此银行行是自有账户转账，请指定另一侧银行流水")
    if not manual_match(by_id[provider].row, by_id[bank].row, mappings):
      fail("matches", "指定流水的日期、金额、方向、账户或渠道不一致")
    matches[bank] = provider
  for identity in body.transfer_accounts:
    if identity not in by_id or by_id[identity].row.source != "ccb":
      fail("rows", "指定独立交易或转账对方时必须使用本账簿的银行行 ID")
  selected = selected_rows if selected_rows is not None else set(body.rows)
  start = body.start.isoformat() if body.start else ""
  end = body.end.isoformat() if body.end else "9999-12-31"
  groups = [
    group
    for group in reconcile(
      list(by_id.values()),
      mappings,
      coverage,
      frozen=frozen,
      matches=matches,
      independent=independent,
      omitted=omitted,
      platform_coverage=platform_coverage,
    )
    if start <= group.primary[0].row.day <= end
    and (not selected or any(item.id in selected for item in group.items))
  ]
  checking = set()
  for group in groups:
    ids = {item.id for item in group.items}
    owners = set().union(*(existing.owners.get(identity, set()) for identity in ids))
    if len(owners) > 1 and "合并扣款" in group.inferred:
      checking.update(owners)
    if len(owners) == 1:
      (tx,) = owners
      if (
        ids - existing.evidence[tx]
        or group.counterpart
        or group.primary[0].id in body.transfer_accounts
      ):
        checking.add(tx)
  postings = {}
  for batch in batches(sorted(checking)):
    postings.update(await graph.postings(batch, dimensions=False))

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
    )
    for group in groups
  ]
  filtered = [row for row in rows if _counts_as(row["status"], body.status)]
  page = filtered[body.offset : body.offset + body.limit]
  payload = encoded({"args": body.model_dump(mode="json", exclude={"token"}), "rows": page})
  return Plan(
    page,
    hashlib.sha256(payload.encode()).hexdigest(),
    len(filtered),
    mappings,
    _summarize(rows, body.group_by, body.offset)
    if not body.detail and selected_rows is None
    else {},
    funding_accounts,
  ), context


def _summarize(rows: list[Data], by: str, offset: int) -> Data:
  def bucket():
    return [0, ZERO]

  statuses = defaultdict(bucket)
  reasons = defaultdict(bucket)
  subjects = defaultdict(bucket)

  def add(target, key, value):
    target[key][0] += 1
    target[key][1] += value

  for row in rows:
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
    "statuses": top(statuses, 9),
    "pending_reasons": top(reasons, 12),
    "by": by,
    "subjects": top(subjects, 12, offset),
  }


async def preview(graph: Graph, body: Preview) -> Data:
  result, _ = await plan(graph, body)
  if not body.detail:
    return {"total": result.total, "summary": result.summary}
  return {
    "rows": result.rows,
    "token": result.token,
    "total": result.total,
    "methods": result.methods,
  }


async def generate(graph: Graph, body: Generate) -> Data:
  if not body.detail:
    fail("detail", "先用 detail=True 预览并确认明细页")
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
  restored = set(body.restore) & {
    item["id"] for row in result.rows for item in row["items"]
  }
  replaced = [identity for (_, target), identity in decisions.items() if target in restored]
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
    if row["status"] == "link":
      if row["attach"]:
        linked.add(row["voucher"])
        links.extend((row["voucher"], item, "evidence") for item in row["attach"])
      for owner, bank_ids in row["shared_attach"].items():
        linked.add(owner)
        for bank_id in bank_ids:
          links.extend([(owner, bank_id, "evidence"), (owner, bank_id, "bill_shared_bank")])
    if row["status"] == "ready":
      for item in row["items"][: row["primary_count"]]:
        identity = item["id"]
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
    await graph.uow.relations.delete_many(replaced)
  await graph.links(links)
  await graph.append_postings(entries)
  return {
    "drafts": new,
    "linked": sorted(linked),
  }


async def check_drafts_for_post(graph: Graph, book: int, docs: list[Data]) -> None:
  selected = {
    identity
    for doc in docs
    if (doc.get("reference") or "").startswith("bill:")
    for identity in doc["evidence"]
  }
  if not selected:
    return
  result, _ = await plan(
    graph,
    Preview(book=book, detail=True, status="pending"),
    selected_rows=selected,
  )
  if result.rows:
    fail("transaction", "账单对账有待处理项，请重新预览：" + result.rows[0]["reason"], 409)


async def post_bills(graph: Graph, body: PostBills) -> Data:
  if not (body.vouchers or body.start or body.end):
    fail("start", "请指定账单日期范围或已复核的凭证 ID")
  if body.start and body.end and body.start > body.end:
    fail("start", "起始日期晚于结束日期")
  start = body.start.isoformat() if body.start else ""
  end = body.end.isoformat() if body.end else "9999-12-31"
  candidates = {
    row_id(block): row["date"]
    for block in await graph.children(body.book, "transaction")
    if (row := content(block))["state"] == "draft"
    and (row.get("reference") or "").startswith("bill:")
    and start <= row["date"] <= end
  }
  if body.vouchers and set(body.vouchers) - candidates.keys():
    fail("vouchers", "存在不属于本账簿、本日期范围或尚未入账账单草稿的凭证")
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
  }
