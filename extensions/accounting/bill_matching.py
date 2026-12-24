"""Reconcile immutable statement rows by funds movement before assigning accounts."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from .bill_formats import BillRow, CARD, ZERO

BANK_ACCOUNT_TRANSFERS = {"转账支取", "转账存入", "跨行转出"}
BANK_TRANSFERS = BANK_ACCOUNT_TRANSFERS | {"基金赎回", "支付机构提现", "还款"}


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
    row.kind.startswith(("零钱通转出-到CCB", "零钱通转出-到建设银行"))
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
    if mapped == account and method.startswith("建行账户(")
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
  if card and card[1] == "建设银行":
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


def manual_match(row: BillRow, bank: BillRow, methods: dict[str, int]) -> bool:
  if row.source == "ccb" and bank.source == "ccb":
    return (
      not ignored(row)
      and not ignored(bank)
      and row.day == bank.day
      and flow(row) == -flow(bank)
      and row.bank_account != bank.bank_account
      and (not row.bank_peer.strip("*") or _peer_matches(row.bank_peer, bank.bank_account))
      and (not bank.bank_peer.strip("*") or _peer_matches(bank.bank_peer, row.bank_account))
    )
  if (
    row.source not in {"wechat", "alipay"}
    or bank.source != "ccb"
    or ignored(row)
    or ignored(bank)
    or row.mixed
    or (row.day != bank.day and not _redemption(row, bank))
    or flow(row) != flow(bank)
    or (
      _channel(bank) not in {"", row.source}
      and not (_channel(bank) == "other" and _redemption(row, bank))
    )
  ):
    return False
  if not row.method and row.transfer:
    return True
  card = CARD.fullmatch(row.method)
  return bool(
    card
    and card[1] == "建设银行"
    and (not card[3] or bank.bank_account.endswith(card[3]))
    and (
      not methods.get(row.method)
      or not methods.get(bank.method)
      or methods[row.method] == methods[bank.method]
    )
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
        for bank in index.get((item.row.day, total), []):
          if bank.id not in used and _bank_match(item.row, bank.row, methods):
            options.append((parts, bank))
            for candidate in [*parts, bank]:
              uses[candidate.id] += 1
  return [
    Group(parts, [bank], inferred={"合并扣款"} | _bank_inference(bank))
    for parts, bank in options
    if all(uses[item.id] == 1 for item in [*parts, bank])
  ], set(uses)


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
    if group.unclear_transfer and primary.row.kind == "还款" and detail.row.transfer:
      group.pending = ""
      group.unclear_transfer = False
    if primary.row.source == "ccb":
      group.inferred.update(_bank_inference(primary))
    if inferred:
      group.inferred.add("美团同额多候选")
    attached.add(detail.id)
  return [
    Group([item], pending="美团明细缺少唯一的资金流水")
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
    and card[1] == "建设银行"
    and (
      bank.bank_account.endswith(card[3])
      if card[3]
      else len(_bank_methods(methods, account)) != 1
      and (account is None or methods.get(bank.method) in {None, account})
    )
    and (_channel(bank) in {"", row.source} or _redemption(row, bank))
  )


def bank_accounts(
  coverage: list[tuple[str, str, str]], methods: dict[str, int]
) -> set[str]:
  return {account for account, _, _ in coverage} | {
    method[5:-1]
    for method in methods
    if method.startswith("建行账户(") and method.endswith(")")
  }


def bank_counterparts(
  row: BillRow, accounts: set[str], methods: dict[str, int]
) -> set[str]:
  peers = {
    f"建行账户({account})"
    for account in accounts - {row.bank_account}
    if _peer_matches(row.bank_peer, account)
  }
  tail = row.bank_peer[-4:]
  saved_card = f"建设银行储蓄卡({tail})"
  if (
    not peers
    and len(row.bank_peer) >= 5
    and tail.isdigit()
    and row.bank_peer.replace("*", "").isdigit()
    and not row.bank_account.endswith(tail)
    and methods.get(saved_card) is not None
  ):
    peers.add(saved_card)
  return peers


def _bank_standalone(
  bank: Item,
  peers: set[str],
  conflicts: set[int],
  platform_coverage: tuple[tuple[str, str, str], ...],
  independent: set[int],
) -> Group:
  row = bank.row
  if bank.id in conflicts and (peers or row.kind in BANK_TRANSFERS):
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
  if bank.id in independent:
    return Group([bank])
  if bank.id in conflicts:
    return Group(
      [bank],
      pending="银行流水有未确定的候选，请用 matches 指定对应行，"
      "或用 independent 确认为独立交易",
    )
  channel = _channel(row)
  if channel in {"wechat", "alipay", "meituan"} or (
    not channel and row.kind in {"消费", "充值", "消费退货", "支付机构提现", "还款"}
  ):
    if not any(
      (not channel or channel == source) and start <= row.day <= end
      for source, start, end in platform_coverage
    ):
      return Group(
        [bank], pending="尚未导入当日平台明细，请先导入，或用 independent 确认为独立交易"
      )
  return Group([bank])


def reconcile(  # noqa: PLR0913
  items: list[Item],
  methods: dict[str, int],
  coverage: list[tuple[str, str, str]],
  *,
  frozen: tuple[list[Item], ...] = (),
  matches: dict[int, int] | None = None,
  independent: set[int] | None = None,
  platform_coverage: tuple[tuple[str, str, str], ...] = (),
  omitted: set[int] | None = None,
) -> list[Group]:
  items = sorted(items, key=lambda item: item.order)
  independent = independent or set()
  groups = []
  fixed = set()
  omitted = omitted or set()
  for owned in frozen:
    owned = sorted(owned, key=lambda item: item.order)
    platforms = [item for item in owned if item.row.source in {"wechat", "alipay"}]
    bank_rows = [item for item in owned if item.row.source == "ccb"]
    primary = platforms or bank_rows[:1] or owned[:1]
    details = [
      (primary[0], item) for item in owned if item not in primary and item not in bank_rows
    ]
    reasons = (
      set().union(*(_bank_inference(bank) for bank in bank_rows)) if platforms else set()
    )
    if len(platforms) > 1 and bank_rows:
      reasons.add("合并扣款")
    groups.append(
      Group(primary, bank_rows if platforms else bank_rows[1:], details, reasons)
    )
    fixed.update(item.id for item in owned)
  by_id = {item.id: item for item in items}
  for bank_id, provider_id in (matches or {}).items():
    bank, provider = by_id[bank_id], by_id[provider_id]
    groups.append(
      Group([provider], [bank], inferred={"用户指定流水"} | _bank_inference(bank))
    )
    if provider.row.source == "ccb" and flow(provider.row) > ZERO:
      groups[-1] = Group([bank], [provider], inferred={"用户指定流水"})
    fixed.update((bank.id, provider.id))

  for item in items:
    if item.id in omitted and item.id not in fixed:
      groups.append(Group([item], pending="用户选择忽略"))
  fixed.update(omitted)
  banks = [
    item
    for item in items
    if item.id not in fixed and item.row.source == "ccb" and not ignored(item.row)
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
      and item.id not in independent
      and not counterparts[item.id]
      and item.row.kind not in BANK_ACCOUNT_TRANSFERS
    ]
  )

  def same_funds(item: Item) -> list[Item]:
    row = item.row
    matches_today = bank_index[row.day, flow(row)]
    if not row.kind.startswith(("零钱通转出-到CCB", "零钱通转出-到建设银行")):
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

  candidates = {
    item.id: [
      bank
      for bank in same_funds(item)
      if item.id not in independent
      and not item.row.mixed
      and _bank_match(item.row, bank.row, methods)
    ]
    for item in providers
  }
  # Explicit channels take precedence over masked bank memos.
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
    reasons = _bank_inference(bank)
    if inferred:
      reasons.add("同日同额多候选")
    if item.row.day != bank.row.day:
      reasons.add("零钱通赎回跨日到账")
    groups.append(Group([item], [bank], inferred=reasons))
    linked.add(item.id)
  combined, combined_candidates = _combined(
    [
      item
      for item in providers
      if item.id not in linked
      and item.id not in independent
      and not item.row.mixed
      and not any(b.id not in used for b in candidates[item.id])
    ],
    bank_index,
    methods,
    used,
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
  # Include frozen owners: a later extra bank row still needs a decision if it
  # could represent money already recorded by a platform voucher.
  for item in items:
    row = item.row
    if (
      row.source not in {"wechat", "alipay"}
      or ignored(row)
      or item.id in linked
      or item.id in omitted
    ):
      continue
    possible = [
      bank
      for bank in (banks_by_day[row.day] if row.mixed else same_funds(item))
      if bank.id not in used
      and _could_be_banked(row, bank.row, methods)
      and (not row.mixed or ZERO < -flow(bank.row) <= -flow(row))
    ]
    conflicts.update(bank.id for bank in possible)
    if item.id in fixed:
      continue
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
      pending = (
        "混合支付缺少各账户实扣金额，请用 accounting_create_draft "
        "按实扣拆分并将平台和银行行 ID 填入 evidence"
      )
    elif row.transfer and not row.method:
      pending = (
        "钱包转账缺少明确用途的银行流水，请用 matches 指定，"
        "或确认独立交易后用 funding_accounts 指定实际资金来源"
      )
    elif item.id not in independent and (covered or possible or item.id in conflicts):
      pending = "平台行没有可确定的银行流水，请用 matches 指定对应行"
    elif row.direction in {"/", "不计收支"} and not (
      row.transfer or row.status in {"退款成功", "赔付成功"}
    ):
      pending = "中性交易缺少明确的资金方向"
    groups.append(Group([item], pending=pending))

  transfer_index = _fund_index([item for item in items if item.row.source == "ccb"])
  for bank in banks:
    if bank.id not in used:
      if any(
        _transfer_candidate(bank.row, other.row)
        for other in transfer_index[bank.row.day, -flow(bank.row)]
      ):
        conflicts.add(bank.id)
      groups.append(
        _bank_standalone(
          bank, counterparts[bank.id], conflicts, platform_coverage, independent
        )
      )
  groups.extend(
    Group([item])
    for item in items
    if item.id not in fixed
    and item.row.source == "meituan"
    and (item.row.method == "美团月付" or item.id in independent)
    and not ignored(item.row)
  )
  groups.extend(
    _merchants(
      [
        group
        for group in groups
        if all(item.id not in independent for item in group.primary)
      ],
      [
        item
        for item in items
        if item.id not in fixed
        and item.row.source == "meituan"
        and item.row.method != "美团月付"
        and item.id not in independent
        and not ignored(item.row)
      ],
      methods,
    )
  )
  groups.extend(
    Group([item], pending="无资金变动")
    for item in items
    if item.id not in fixed and ignored(item.row)
  )
  return sorted(groups, key=lambda group: group.primary[0].order)
