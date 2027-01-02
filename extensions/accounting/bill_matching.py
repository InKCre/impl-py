"""Reconcile immutable statement rows by funds movement before assigning accounts."""

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

from .bill_formats import BANKS, BillRow, CARD, ZERO, bank_for_method

BANK_ACCOUNT_TRANSFERS = {"转账支取", "转账存入", "跨行转出", "转账收入", "转账支出"}
BANK_TRANSFERS = BANK_ACCOUNT_TRANSFERS | {"基金赎回", "支付机构提现", "还款", "充值"}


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
  counterpart: str = ""
  unclear_transfer: bool = False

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
  if row.source == "wechat" and row.kind == "零钱提现":
    return row.value - Decimal(row.fee)
  if row.source == "wechat" and row.kind.startswith("零钱通转出-到"):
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


def _transfer_candidate(row: BillRow, other: BillRow) -> bool:
  if row.bank_account == other.bank_account:
    return False
  first = _peer_matches(row.bank_peer, other.bank_account)
  second = _peer_matches(other.bank_peer, row.bank_account)
  return (
    first
    and (second or not other.bank_peer.strip("*"))
    or second
    and not row.bank_peer.strip("*")
  )


def _redemption(row: BillRow, bank: BillRow) -> bool:
  return (
    row.kind.startswith("零钱通转出-到")
    and row.transfer == "零钱通"
    and bank.kind == "基金赎回"
    and ZERO < flow(bank)
    and 0 <= (date.fromisoformat(bank.day) - date.fromisoformat(row.day)).days <= 7
  )


def _bank_transfers(banks: list[Item]) -> list[Group]:
  by_day_value = _fund_index(banks)
  options: dict[int, list[Item]] = {}
  for item in banks:
    row = item.row
    options[item.id] = [
      other
      for other in by_day_value[row.day, -flow(row)]
      if _transfer_candidate(row, other.row)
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


def _bank_methods(methods: dict[str, int], account: int | None) -> set[str]:
  if account is None:
    return set()
  return {
    method
    for method, mapped in methods.items()
    if mapped == account and bank_for_method(method)
  }


def _bank_match(
  row: BillRow, bank: BillRow, methods: dict[str, int], *, merchant_direct: bool = False
) -> bool:
  channel = _channel(bank)
  if bank.kind == "基金赎回" and not _redemption(row, bank):
    return False
  if bank.kind == "支付机构提现" and row.kind != "零钱提现":
    return False
  card = CARD.fullmatch(row.method)
  if card and card[1] == BANKS[bank.source].name:
    mapped, actual = methods.get(row.method), methods.get(bank.method)
    if (
      (card[3] and not bank.bank_account.endswith(card[3]))
      or (not card[3] and _bank_methods(methods, mapped) != {bank.method})
      or (mapped is not None and actual is not None and mapped != actual)
    ):
      return False
    permitted = {"", "meituan"} if merchant_direct else {"", row.source}
    return (
      channel in permitted
      or (_redemption(row, bank) and channel == "other")
      or (
        bank.kind == "支付机构提现" and row.kind == "零钱提现" and channel in {"", "wechat"}
      )
    )
  return (
    not merchant_direct
    and row.source == "alipay"
    and row.transfer in {"支付宝余额", "支付宝小荷包"}
    and not row.method
    and channel == "alipay"
    and bank.kind == "充值"
    and flow(bank) < ZERO
  )


def _manual_compatible(
  row: BillRow,
  bank: BillRow,
  methods: dict[str, int],
  funding: int | None = None,
) -> bool:
  if not bank.is_bank or ignored(row) or ignored(bank):
    return False
  if row.is_bank:
    return (
      flow(row) * flow(bank) < ZERO
      and row.bank_account != bank.bank_account
      and (not row.bank_peer.strip("*") or _peer_matches(row.bank_peer, bank.bank_account))
      and (not bank.bank_peer.strip("*") or _peer_matches(bank.bank_peer, row.bank_account))
    )
  source = {"微信支付": "wechat", "支付宝支付": "alipay"}.get(row.method, row.source)
  if (
    row.source not in {"wechat", "alipay", "meituan"}
    or flow(row) * flow(bank) <= ZERO
    or (
      _channel(bank) not in {"", source}
      and not (_channel(bank) == "other" and _redemption(row, bank))
    )
  ):
    return False
  if not row.method and row.transfer:
    return True
  if row.source == "meituan" and source != row.source:
    return funding is not None and funding == methods.get(bank.method)
  card = CARD.fullmatch(row.method)
  return bool(
    card
    and card[1] == BANKS[bank.source].name
    and (not card[3] or bank.bank_account.endswith(card[3]))
    and (
      not methods.get(row.method)
      or not methods.get(bank.method)
      or methods[row.method] == methods[bank.method]
    )
  )


def manual_groups(
  items: dict[int, Item],
  pairs: set[tuple[int, int]],
  methods: dict[str, int],
  funding: dict[int, int],
  accounts: set[str],
) -> list[Group]:
  by_bank: defaultdict[int, set[int]] = defaultdict(set)
  by_provider: defaultdict[int, set[int]] = defaultdict(set)
  for bank, provider in pairs:
    by_bank[bank].add(provider)
    by_provider[provider].add(bank)
  if (
    by_bank.keys() & by_provider.keys()
    or (by_bank.keys() | by_provider.keys()) - items.keys()
  ):
    raise ValueError("指定的证据重复或不属于本账簿")
  if any(not items[bank].row.is_bank for bank in by_bank):
    raise ValueError("matches 的键须为银行行 ID，值为对应的平台明细或另一侧银行行 ID")
  if any(
    len(by_bank[bank]) > 1 and len(by_provider[provider]) > 1 for bank, provider in pairs
  ):
    raise ValueError("请指定一对一、一对多或多对一的对应流水")
  result = []
  remaining = set(by_bank)
  for bank in sorted(by_bank):
    if bank not in remaining:
      continue
    providers = by_bank[bank]
    banks = set().union(*(by_provider[provider] for provider in providers))
    remaining.difference_update(banks)
    bank_items = sorted(
      (items[identity] for identity in banks), key=lambda item: item.order
    )
    primary = sorted(
      (items[identity] for identity in providers), key=lambda item: item.order
    )
    bank_transfer = primary[0].row.is_bank
    if any((item.row.is_bank) != bank_transfer for item in primary):
      raise ValueError("同组流水必须使用相同的对账类型")
    for bank_item in bank_items:
      if not bank_transfer and bank_counterparts(bank_item.row, accounts, methods):
        raise ValueError("此银行行是自有账户转账，请指定另一侧银行流水")
      if any(
        not _manual_compatible(item.row, bank_item.row, methods, funding.get(item.id))
        for item in primary
      ):
        raise ValueError("指定流水的方向、账户或渠道不一致")
    primary_flow = sum((flow(item.row) for item in primary), ZERO)
    bank_flow = sum((flow(item.row) for item in bank_items), ZERO)
    if any(item.row.mixed for item in primary):
      balanced = len(primary) == len(bank_items) == 1 and primary_flow <= bank_flow < ZERO
    else:
      balanced = primary_flow == (-bank_flow if bank_transfer else bank_flow)
    if not balanced:
      raise ValueError("指定流水的合计金额不一致")
    if not bank_transfer and len({item.row.bank_account for item in bank_items}) != 1:
      raise ValueError("同组平台扣款必须对应同一银行账户")
    reasons = {"用户指定流水"}
    if len(primary) + len(bank_items) > 2:
      reasons.add("用户指定合并或拆分流水")
    if len({item.row.day for item in [*primary, *bank_items]}) > 1:
      reasons.add("对应流水交易日期不同")
    if bank_transfer:
      if primary_flow > ZERO:
        primary, bank_items = bank_items, primary
    else:
      for item in bank_items:
        reasons.update(_bank_inference(item))
    result.append(Group(primary, bank_items, inferred=reasons))
  return result


def _allocate(
  candidates: dict[int, list[Item]], items: list[Item], used: set[int]
) -> list[tuple[Item, Item, bool]]:
  """Assign identical candidate sets only when the counts agree."""
  groups: defaultdict[int, list[Item]] = defaultdict(list)
  right = {}
  signatures = {}
  populations = {}
  for item in items:
    choices = candidates.get(item.id)
    if not choices:
      continue
    key = id(choices)
    if key not in signatures:
      available = sorted((x for x in choices if x.id not in used), key=lambda x: x.order)
      signature = tuple(x.id for x in available)
      signatures[key] = populations.setdefault(signature, len(populations))
      right.update((x.id, x) for x in available)
    groups[signatures[key]].append(item)
  populated = {
    signature: groups[index] for signature, index in populations.items() if signature
  }
  owners: defaultdict[int, int] = defaultdict(int)
  for choices in populated:
    for identity in choices:
      owners[identity] += 1
  pairs = []
  for choices, left in populated.items():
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
  providers: list[Item], index: dict, methods: dict[str, int], used: set[int], together
) -> tuple[list[Group], set[int]]:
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
      for other in rows[start + 1 : start + 3]:
        if _seconds(item.row, other.row) > 60:
          break
        parts = [*parts, other]
        total = sum((flow(part.row) for part in parts), ZERO)
        banks = [
          bank
          for bank in index.get((item.row.day, total), [])
          if bank.id not in used
          and _bank_match(item.row, bank.row, methods)
          and all(together(part, bank) for part in parts)
        ]
        if banks:
          options.append((parts, banks))
          for candidate in [*parts, *banks]:
            uses[candidate.id] += 1
  return [
    Group(parts, banks, inferred={"合并扣款"} | _bank_inference(banks[0]))
    for parts, banks in options
    if len(banks) == 1 and all(uses[item.id] == 1 for item in [*parts, *banks])
  ], set(uses)


def _merchants(
  groups: list[Group],
  merchants: list[Item],
  methods: dict[str, int],
  together,
  independent: set[int],
) -> list[Group]:
  by_source: defaultdict[tuple[str, Decimal], list[Item]] = defaultdict(list)
  owners = {}
  for group in groups:
    for item in group.primary:
      owners[item.id] = group
      by_source["bank" if item.row.is_bank else item.row.source, flow(item.row)].append(
        item
      )
    if len(group.primary) == 1 and not group.primary[0].row.is_bank:
      for bank in group.bank:
        owners[bank.id] = group
        by_source["bank", flow(bank.row)].append(bank)
  candidates = {}
  for detail in merchants:
    row = detail.row
    source = {"微信支付": "wechat", "支付宝支付": "alipay"}.get(row.method, "bank")
    candidates[detail.id] = [
      item
      for item in by_source[source, flow(row)]
      if together(detail, item)
      and (
        item.row.day == row.day
        and _bank_match(row, item.row, methods, merchant_direct=True)
        if source == "bank"
        else "美团" in (item.row.name + item.row.party + item.row.kind)
        and _seconds(item.row, row) <= (10 if source == "wechat" else 120)
      )
    ]
  attached = set()
  for detail, primary, inferred in _allocate(candidates, merchants, set()):
    group = owners[primary.id]
    group.details.append(
      (primary if primary in group.primary else group.primary[0], detail)
    )
    if group.unclear_transfer and primary.row.kind == "还款" and detail.row.transfer:
      group.pending = ""
      group.unclear_transfer = False
    if primary.row.is_bank:
      group.inferred.update(_bank_inference(primary))
    if inferred:
      group.inferred.add("美团同额多候选")
    attached.add(detail.id)
  return [
    Group([item], pending="" if item.id in independent else "美团明细缺少唯一的资金流水")
    for item in merchants
    if item.id not in attached
  ]


def _bank_inference(bank: Item) -> set[str]:
  return {"银行附言缺少渠道佐证"} if not _channel(bank.row) else set()


def _could_be_banked(row: BillRow, bank: BillRow, methods: dict[str, int]) -> bool:
  """Block plausible duplicates even when there is too little evidence to match."""
  if _bank_match(row, bank, methods):
    return True
  if not row.method and row.transfer and bank.kind == "充值":
    return _channel(bank) in {"", row.source}
  card = CARD.fullmatch(row.method)
  account = methods.get(row.method)
  return bool(
    card
    and card[1] == BANKS[bank.source].name
    and (
      bank.bank_account.endswith(card[3])
      if card[3]
      else len(_bank_methods(methods, account)) != 1
      and (account is None or methods.get(bank.method) in {None, account})
    )
    and (_channel(bank) in {"", row.source} or _redemption(row, bank))
  )


@dataclass(frozen=True)
class BankPeriod:
  source: str
  account: str
  start: str
  end: str

  def covers(self, bank: str, tail: str | None, day: str) -> bool:
    return (
      BANKS[self.source].name == bank
      and (not tail or self.account.endswith(tail))
      and self.start <= day <= self.end
    )


def bank_accounts(coverage: list[BankPeriod], methods: dict[str, int]) -> set[str]:
  return {BANKS[p.source].method(p.account) for p in coverage} | {
    method for method in methods if bank_for_method(method)
  }


def bank_counterparts(
  row: BillRow, accounts: set[str], methods: dict[str, int]
) -> set[str]:
  peers = {
    method
    for method in accounts
    if method != row.method and _peer_matches(row.bank_peer, method.partition("(")[2][:-1])
  }
  tail = row.bank_peer[-4:]
  if (
    not peers
    and "*" in row.bank_peer
    and len(row.bank_peer) >= 5
    and tail.isdigit()
    and row.bank_peer.replace("*", "").isdigit()
    and not row.bank_account.endswith(tail)
  ):
    peers.update(
      bank.saved_card(tail) for bank in BANKS.values() if bank.saved_card(tail) in methods
    )
  return peers


def _bank_standalone(
  bank: Item,
  peers: set[str],
  conflicts: set[int],
) -> Group:
  row = bank.row
  if bank.id in conflicts and (peers or row.kind in BANK_ACCOUNT_TRANSFERS):
    return Group([bank], pending="自有账户互转的另一侧不唯一，请用 matches 指定对方流水")
  if len(peers) == 1:
    return Group([bank], counterpart=next(iter(peers)))
  if peers or row.kind in BANK_TRANSFERS:
    return Group(
      [bank],
      unclear_transfer=True,
      pending="转账对方未唯一确定，请用 transfer_accounts 指定资金科目，"
      "或用 overrides 指定对外收支科目",
    )
  if bank.id in conflicts:
    return Group(
      [bank],
      pending="银行流水有未确定的候选，请用 matches 指定对应行，或逐对确认 separate_from",
    )
  return Group([bank])


def reconcile(  # noqa: PLR0913
  items: list[Item],
  methods: dict[str, int],
  coverage: list[BankPeriod],
  *,
  matches: list[Group] | None = None,
  independent: set[int] | None = None,
  separate: set[frozenset[int]] | None = None,
  omitted: set[int] | None = None,
) -> list[Group]:
  items = sorted(items, key=lambda item: item.order)
  independent = independent or set()
  groups = []
  fixed = set()
  omitted = omitted or set()
  distinct: defaultdict[int, set[int]] = defaultdict(set)
  for first, second in separate or ():
    distinct[first].add(second)
    distinct[second].add(first)

  def together(left: Item, right: Item) -> bool:
    return right.id not in distinct.get(left.id, ())

  for group in matches or ():
    groups.append(replace(group, details=list(group.details), inferred=set(group.inferred)))
    fixed.update(item.id for item in group.items)

  for item in items:
    if item.id in omitted and item.id not in fixed:
      groups.append(Group([item], pending="用户选择忽略"))
  fixed.update(omitted)
  banks = [
    item
    for item in items
    if item.id not in fixed and item.row.is_bank and not ignored(item.row)
  ]
  providers = [
    item
    for item in items
    if item.id not in fixed
    and item.row.source in {"wechat", "alipay"}
    and not ignored(item.row)
  ]
  accounts = bank_accounts(coverage, methods)
  counterparts = {bank.id: bank_counterparts(bank.row, accounts, methods) for bank in banks}
  groups.extend(_bank_transfers(banks))
  used = {item.id for group in groups for item in group.items}
  bank_index = _fund_index(
    [
      item
      for item in banks
      if item.id not in used
      and not counterparts[item.id]
      and item.row.kind not in BANK_ACCOUNT_TRANSFERS
    ]
  )

  def same_funds(item: Item) -> list[Item]:
    row = item.row
    matches_today = bank_index[row.day, flow(row)]
    if not row.kind.startswith("零钱通转出-到"):
      return matches_today
    day = date.fromisoformat(row.day)
    return [
      *matches_today,
      *(
        bank
        for delay in range(1, 8)
        for bank in bank_index.get(
          ((day + timedelta(days=delay)).isoformat(), flow(row)), []
        )
        if _redemption(row, bank.row)
      ),
    ]

  candidates = {}
  explicit = {}
  choice_cache = {}
  for item in providers:
    row = item.row
    key = (row.day, flow(row), row.source, row.kind, row.method, row.transfer)
    if key not in choice_cache:
      choices = [bank for bank in same_funds(item) if _bank_match(row, bank.row, methods)]
      choice_cache[key] = (
        choices,
        [bank for bank in choices if _channel(bank.row) == row.source],
      )
    choices, preferred = choice_cache[key]
    if row.mixed:
      choices, preferred = [], []
    elif item.id in distinct:
      choices = [bank for bank in choices if together(item, bank)]
      preferred = [bank for bank in preferred if together(item, bank)]
    if not row.method and len({bank.row.bank_account for bank in choices}) > 1:
      choices, preferred = [], []
    candidates[item.id], explicit[item.id] = choices, preferred
  # Explicit channels take precedence over masked bank memos.
  pairs = _allocate(explicit, providers, used)
  linked = {item.id for item, _, _ in pairs}
  pairs += _allocate(
    candidates, [item for item in providers if item.id not in linked], used
  )
  for item, bank, inferred in pairs:
    reasons = _bank_inference(bank)
    if inferred:
      reasons.add("同日同额多候选")
    if not item.row.method and item.row.transfer:
      reasons.add("钱包充值付款账户由银行流水推断")
    if item.row.day != bank.row.day:
      reasons.add("零钱通赎回跨日到账")
    groups.append(Group([item], [bank], inferred=reasons))
    linked.add(item.id)
  combined, combined_candidates = _combined(
    [
      item
      for item in providers
      if item.id not in linked
      and not item.row.mixed
      and not any(b.id not in used for b in candidates[item.id])
    ],
    bank_index,
    methods,
    used,
    together,
  )
  for group in combined:
    used.add(group.bank[0].id)
    linked.update(item.id for item in group.primary)
  groups += combined

  banks_by_day: defaultdict[str, list[Item]] = defaultdict(list)
  for rows in bank_index.values():
    for bank in rows:
      banks_by_day[bank.row.day].append(bank)
  conflicts = set(combined_candidates)
  for group in groups:
    if len(group.primary) > 1:
      first = group.primary[0].row
      total = sum((flow(item.row) for item in group.primary), ZERO)
      conflicts.update(
        bank.id
        for bank in bank_index[first.day, total]
        if bank.id not in used and _could_be_banked(first, bank.row, methods)
      )
  uncertain = {}
  for item in items:
    row = item.row
    if (
      row.source not in {"wechat", "alipay"}
      or ignored(row)
      or item.id in linked
      or item.id in fixed
    ):
      continue
    key = (
      row.day,
      flow(row),
      row.source,
      row.kind,
      row.method,
      row.transfer,
      row.mixed,
      item.id if item.id in distinct else None,
    )
    if key not in uncertain:
      possible = {
        bank.id
        for bank in (banks_by_day[row.day] if row.mixed else same_funds(item))
        if bank.id not in used
        and together(item, bank)
        and _could_be_banked(row, bank.row, methods)
        and (not row.mixed or ZERO < -flow(bank.row) <= -flow(row))
      }
      conflicts.update(possible)
      uncertain[key] = bool(possible)
    card = CARD.fullmatch(row.method)
    covered = card and any(period.covers(card[1], card[3], row.day) for period in coverage)
    pending = ""
    if row.mixed:
      pending = "混合支付缺少各账户实扣金额，请用 matches 指定实际银行扣款行"
    elif row.transfer and not row.method:
      pending = (
        "钱包转账缺少明确用途的银行流水，请用 matches 指定，"
        "或确认独立交易后用 funding_accounts 指定实际资金来源"
      )
    elif uncertain[key] or item.id in conflicts or (covered and item.id not in independent):
      pending = "平台行没有可确定的银行流水，请用 matches 指定对应行"
    elif row.direction in {"/", "不计收支"} and not (
      row.transfer or row.status in {"退款成功", "赔付成功"}
    ):
      pending = "中性交易缺少明确的资金方向"
    groups.append(Group([item], pending=pending))

  transfer_index = _fund_index([item for item in items if item.row.is_bank])
  for bank in banks:
    if bank.id not in used:
      if any(
        _transfer_candidate(bank.row, other.row)
        for other in transfer_index[bank.row.day, -flow(bank.row)]
      ):
        conflicts.add(bank.id)
      groups.append(_bank_standalone(bank, counterparts[bank.id], conflicts))
  groups.extend(
    Group([item])
    for item in items
    if item.id not in fixed
    and item.row.source == "meituan"
    and item.row.method == "美团月付"
    and not ignored(item.row)
  )
  groups.extend(
    _merchants(
      groups,
      [
        item
        for item in items
        if item.id not in fixed
        and item.row.source == "meituan"
        and item.row.method != "美团月付"
        and not ignored(item.row)
      ],
      methods,
      together,
      independent,
    )
  )
  groups.extend(
    Group([item], pending="无资金变动")
    for item in items
    if item.id not in fixed and ignored(item.row)
  )
  return sorted(groups, key=lambda group: group.primary[0].order)
