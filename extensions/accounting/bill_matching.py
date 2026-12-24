"""Reconcile immutable statement rows by funds movement before assigning accounts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import islice

from .bill_formats import BillRow, CARD, ZERO


@dataclass(frozen=True)
class Item:
  id: int
  row: BillRow

  @property
  def order(self) -> tuple[str, str]:
    return self.row.at, self.row.key


@dataclass
class Group:
  primary: list[Item]
  bank: list[Item] = field(default_factory=list)
  details: list[tuple[Item, Item]] = field(default_factory=list)
  inferred: set[str] = field(default_factory=set)
  pending: str = ""

  @property
  def items(self) -> list[Item]:
    return self.primary + self.bank + [detail for _, detail in self.details]

  def detail_for(self, item: Item) -> BillRow | None:
    return next((detail.row for owner, detail in self.details if owner == item), None)


def ignored(row: BillRow) -> bool:
  return not row.value or (
    row.source == "alipay" and row.status == "交易关闭" and row.direction == "不计收支"
  )


def flow(row: BillRow) -> Decimal:
  """Amount added to or removed from the external funding account."""
  if row.kind == "零钱提现":
    return row.value - Decimal(row.fee)
  if row.kind.startswith("零钱通转出-到"):
    return row.value if row.transfer == "零钱通" else -row.value
  if row.transfer:
    return row.value if "小荷包" in row.name and "转出" in row.name else -row.value
  if row.direction == "收入" or row.status in {"退款成功", "赔付成功"}:
    return row.value
  return -row.value


def _peer_matches(peer: str, account: str) -> bool:
  return peer == account or (
    len(peer) >= 5 and "*" in peer and peer[-4:].isdigit() and account.endswith(peer[-4:])
  )


def _bank_transfers(banks: list[Item]) -> list[Group]:
  by_day_value = _fund_index(banks)
  options: dict[int, list[Item]] = {}
  for item in banks:
    row = item.row
    options[item.id] = [
      other
      for other in by_day_value[row.day, -flow(row)]
      if row.bank_account != other.row.bank_account
      and _peer_matches(row.bank_peer, other.row.bank_account)
      and _peer_matches(other.row.bank_peer, row.bank_account)
    ]
  return [
    Group([item], [other])
    for item in banks
    if flow(item.row) < 0
    for other in options[item.id]
    if len(options[item.id]) == len(options[other.id]) == 1
  ]


def _fund_index(rows: list[Item]) -> defaultdict[tuple[str, Decimal], list[Item]]:
  index: defaultdict[tuple[str, Decimal], list[Item]] = defaultdict(list)
  for item in rows:
    index[item.row.day, flow(item.row)].append(item)
  return index


def _channel(bank: BillRow) -> str:
  if bank.note.startswith(("财付通", "微信")):
    return "wechat"
  if bank.note.startswith("支付宝"):
    return "alipay"
  if bank.note.startswith("美团"):
    return "meituan"
  return "" if bank.note in {"", "***"} else "other"


def _bank_match(
  row: BillRow, bank: BillRow, methods: dict[str, int], *, merchant_direct: bool = False
) -> bool:
  channel = _channel(bank)
  card = CARD.fullmatch(row.method)
  if card and card[1] == "建设银行":
    if card[3] and not bank.bank_account.endswith(card[3]):
      return False
    mapped, actual = methods.get(row.method), methods.get(bank.method)
    if mapped is not None and actual is not None and mapped != actual:
      return False
    permitted = {"", "meituan"} if merchant_direct else {"", row.source}
    return channel in permitted or (bank.kind == "支付机构提现" and row.kind == "零钱提现")
  return (
    not merchant_direct
    and row.source == "alipay"
    and row.transfer in {"支付宝余额", "支付宝小荷包"}
    and channel == "alipay"
  )


def _allocate(
  candidates: dict[int, list[Item]], items: list[Item], used: set[int]
) -> list[tuple[Item, Item, bool]]:
  """Assign identical candidate sets only when the counts agree."""
  groups: defaultdict[tuple[int, ...], list[Item]] = defaultdict(list)
  right = {}
  for item in items:
    choices = sorted(
      (x for x in candidates.get(item.id, []) if x.id not in used), key=lambda x: x.order
    )
    if choices:
      groups[tuple(x.id for x in choices)].append(item)
      right.update((x.id, x) for x in choices)
  owners: defaultdict[int, int] = defaultdict(int)
  for choices in groups:
    for identity in choices:
      owners[identity] += 1
  pairs = []
  for choices, left in groups.items():
    if len(choices) == len(left) and all(owners[identity] == 1 for identity in choices):
      pairs.extend(
        (item, right[identity], len(left) > 1)
        for item, identity in zip(left, choices, strict=True)
      )
      used.update(choices)
  return pairs


def _seconds(first: BillRow, second: BillRow) -> float:
  return abs(
    (datetime.fromisoformat(first.at) - datetime.fromisoformat(second.at)).total_seconds()
  )


def _combined(
  providers: list[Item], index: dict, methods: dict[str, int], used: set[int]
) -> list[Group]:
  windows: defaultdict[tuple[str, str], list[Item]] = defaultdict(list)
  for item in providers:
    row = item.row
    if row.source == "alipay" and row.direction == "支出" and not row.mixed:
      windows[row.day, row.method].append(item)
  options = []
  uses: defaultdict[int, int] = defaultdict(int)
  for rows in windows.values():
    for start, item in enumerate(rows):
      parts = [item]
      for other in islice(rows, start + 1, start + 3):
        if _seconds(item.row, other.row) > 60:
          break
        parts = [*parts, other]
        total = sum((flow(part.row) for part in parts), ZERO)
        for bank in index.get((item.row.day, total), []):
          if bank.id not in used and _bank_match(item.row, bank.row, methods):
            options.append((parts, bank))
            for candidate in [*parts, bank]:
              uses[candidate.id] += 1
  return [
    Group(parts, [bank], inferred={"合并扣款"})
    for parts, bank in options
    if all(uses[item.id] == 1 for item in [*parts, bank])
  ]


def _merchants(
  groups: list[Group], merchants: list[Item], methods: dict[str, int]
) -> list[Group]:
  by_source: defaultdict[tuple[str, Decimal], list[Item]] = defaultdict(list)
  owners = {}
  for group in groups:
    for item in group.primary:
      owners[item.id] = group
      by_source[item.row.source, flow(item.row)].append(item)
  candidates = {}
  for detail in merchants:
    row = detail.row
    source = {"微信支付": "wechat", "支付宝支付": "alipay"}.get(row.method, "ccb")
    candidates[detail.id] = [
      item
      for item in by_source[source, flow(row)]
      if (
        item.row.day == row.day
        and _bank_match(row, item.row, methods, merchant_direct=True)
        if source == "ccb"
        else "美团" in (item.row.name + item.row.party + item.row.kind)
        and _seconds(item.row, row) <= (10 if source == "wechat" else 120)
      )
    ]
  attached = set()
  for detail, primary, inferred in _allocate(candidates, merchants, set()):
    group = owners[primary.id]
    group.details.append((primary, detail))
    if inferred:
      group.inferred.add("美团同额多候选")
    attached.add(detail.id)
  return [
    Group([item], pending="美团明细缺少唯一的资金流水")
    for item in merchants
    if item.id not in attached
  ]


def reconcile(
  items: list[Item], methods: dict[str, int], coverage: list[tuple[str, str, str]]
) -> list[Group]:
  items = sorted(items, key=lambda item: item.order)
  banks = [item for item in items if item.row.source == "ccb" and not ignored(item.row)]
  providers = [
    item
    for item in items
    if item.row.source in {"wechat", "alipay"} and not ignored(item.row)
  ]
  groups = _bank_transfers(banks)
  used = {item.id for group in groups for item in group.items}
  bank_index = _fund_index([item for item in banks if item.id not in used])
  candidates = {
    item.id: [
      bank
      for bank in bank_index[item.row.day, flow(item.row)]
      if _bank_match(item.row, bank.row, methods) and not item.row.mixed
    ]
    for item in providers
  }
  # Prefer explicit channel evidence before allocating rows whose bank memo is hidden.
  explicit = {
    item.id: [bank for bank in candidates[item.id] if _channel(bank.row) == item.row.source]
    for item in providers
  }
  pairs = _allocate(explicit, providers, used)
  linked = {item.id for item, _, _ in pairs}
  pairs += _allocate(
    candidates, [item for item in providers if item.id not in linked], used
  )
  for item, bank, inferred in pairs:
    groups.append(Group([item], [bank], inferred={"同日同额多候选"} if inferred else set()))
    linked.add(item.id)
  combined = _combined(
    [item for item in providers if item.id not in linked], bank_index, methods, used
  )
  for group in combined:
    used.add(group.bank[0].id)
    linked.update(item.id for item in group.primary)
  groups += combined

  for item in providers:
    if item.id in linked:
      continue
    row = item.row
    card = CARD.fullmatch(row.method)
    covered = (
      card
      and card[1] == "建设银行"
      and any(
        (not card[3] or acct.endswith(card[3])) and start <= row.day <= end
        for acct, start, end in coverage
      )
    )
    pending = ""
    if row.mixed:
      pending = "混合支付缺少各资金账户的实际扣款额"
    elif covered or candidates[item.id]:
      pending = "银行已覆盖该日，平台行没有可确定的流水"
    elif row.direction in {"/", "不计收支"} and not (
      row.transfer or row.status in {"退款成功", "赔付成功"}
    ):
      pending = "中性交易缺少明确的资金方向"
    groups.append(Group([item], pending=pending))

  accounts = {acct for acct, _, _ in coverage}
  for bank in banks:
    if bank.id not in used:
      row = bank.row
      has_peer = any(
        _peer_matches(row.bank_peer, acct) for acct in accounts - {row.bank_account}
      )
      pending = "本账簿的银行账户互转缺少可确定的另一侧流水" if has_peer else ""
      groups.append(Group([bank], pending=pending))
  groups.extend(
    Group([item])
    for item in items
    if item.row.source == "meituan"
    and item.row.method == "美团月付"
    and not ignored(item.row)
  )
  groups.extend(
    _merchants(
      groups,
      [
        item
        for item in items
        if item.row.source == "meituan"
        and item.row.method != "美团月付"
        and not ignored(item.row)
      ],
      methods,
    )
  )
  groups.extend(Group([item], pending="无资金变动") for item in items if ignored(item.row))
  return sorted(groups, key=lambda group: group.primary[0].order)
