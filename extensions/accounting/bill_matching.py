"""Reconcile immutable statement rows by funds movement before assigning accounts."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from .bill_formats import BillRow, CARD, ZERO

PAYMENT_CHANNELS = {
  "微信支付": ("wechat", timedelta(seconds=10)),
  "支付宝支付": ("alipay", timedelta(seconds=120)),
}
CCB_REDEMPTIONS = ("零钱通转出-到CCB", "零钱通转出-到建设银行")
BANK_ACCOUNT_TRANSFERS = {"转账支取", "转账存入", "跨行转出"}
BANK_TRANSFERS = BANK_ACCOUNT_TRANSFERS | {"基金赎回", "支付机构提现", "还款", "充值"}


@dataclass(frozen=True, slots=True)
class Item:
  id: int
  row: BillRow
  latest_status: str = ""
  status_file: int | None = None

  @property
  def order(self) -> tuple[str, str]:
    return self.row.at, self.row.key


@dataclass(slots=True)
class Group:
  primary: list[Item]
  bank: list[Item] = field(default_factory=list)
  details: dict[int, Item] = field(default_factory=dict)
  inferred: set[str] = field(default_factory=set)
  pending: str = ""
  counterpart: str = ""
  unclear_transfer: bool = False

  @property
  def items(self) -> list[Item]:
    return [*self.primary, *self.bank, *self.details.values()]

  def detail_for(self, item: Item) -> BillRow | None:
    detail = self.details.get(item.id)
    return detail.row if detail else None


type PaymentKey = tuple[str, Decimal, str, str, str, str, bool]
type MatchOptions = list[tuple[list[Item], list[Item]]]
type BankIndex = defaultdict[tuple[str, Decimal], list[Item]]
type Together = Callable[[Item, Item], bool]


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


def _transfer_candidate(row: BillRow, other: BillRow, *, manual: bool = False) -> bool:
  first = _peer_matches(row.bank_peer, other.bank_account)
  second = _peer_matches(other.bank_peer, row.bank_account)
  return (
    row.bank_account != other.bank_account
    and (manual or first or second)
    and (first or not row.bank_peer.strip("*"))
    and (second or not other.bank_peer.strip("*"))
  )


def _redemption(row: BillRow, bank: BillRow) -> bool:
  return (
    row.kind.startswith(CCB_REDEMPTIONS)
    and row.transfer == "零钱通"
    and bank.kind == "基金赎回"
    and ZERO < flow(bank)
    and 0 <= (date.fromisoformat(bank.day) - date.fromisoformat(row.day)).days <= 7
  )


def _bank_transfers(banks: list[Item], items: list[Item]) -> tuple[list[Group], set[int]]:
  outgoing: defaultdict[tuple[str, Decimal, str, str], list[Item]] = defaultdict(list)
  incoming: defaultdict[tuple[str, Decimal, str], list[Item]] = defaultdict(list)
  for item in items:
    row = item.row
    if row.source != "ccb":
      continue
    amount = flow(row)
    if amount < ZERO:
      outgoing[row.day, -amount, row.bank_account, row.bank_peer].append(item)
    else:
      # Either side can identify the other by its last four digits.
      for tail in {row.bank_account[-4:], row.bank_peer[-4:]}:
        incoming[row.day, amount, tail].append(item)

  options: MatchOptions = []
  conflicts: set[int] = set()
  for (day, amount, account, peer), batch in outgoing.items():
    tail = (peer if peer.strip("*") else account)[-4:]
    matches = [
      b for b in incoming[day, amount, tail] if _transfer_candidate(batch[0].row, b.row)
    ]
    if matches:
      conflicts.update(item.id for item in batch)
      conflicts.update(item.id for item in matches)
      options.append((batch, matches))
  # Assigned or ignored rows signal conflicts but cannot pair.
  # Transfers require a unique match, even when both sides have the same count.
  excluded = {item.id for item in items} - {bank.id for bank in banks}
  pairs = [
    Group([a], [b]) for a, b, inferred in _allocate(options, excluded) if not inferred
  ]
  return pairs, conflicts


def _channel(bank: BillRow) -> str:
  if bank.note.startswith(("财付通", "微信")):
    return "wechat"
  if bank.note.startswith("支付宝"):
    return "alipay"
  if bank.note.startswith("美团"):
    return "meituan"
  return "" if bank.note in {"", "***"} else "other"


def _bank_match(
  row: BillRow, bank: BillRow, methods: dict[str, int]
) -> Literal["match", "possible"] | None:
  """Possible duplicates block standalone posting but cannot be paired automatically."""
  channel = _channel(bank)
  compatible = channel in {"", row.source}
  if not row.method and row.transfer and bank.kind == "充值":
    if (
      row.source == channel == "alipay"
      and row.transfer in {"支付宝余额", "支付宝小荷包"}
      and flow(bank) < ZERO
    ):
      return "match"
    return "possible" if compatible else None

  card = CARD.fullmatch(row.method)
  if not card or card[1] != "建设银行":
    return None
  mapped, actual = methods.get(row.method), methods.get(bank.method)
  agree = mapped is None or actual is None or mapped == actual
  if tail := card[3]:
    if not bank.bank_account.endswith(tail):
      return None
    confirmed = agree
    possible = True
  else:
    accounts = {
      method
      for method, account in methods.items()
      if account == mapped and method.startswith("建行账户(")
    }
    # When exactly one account identifies a card without digits, a different
    # bank or incompatible transaction cannot serve as duplicate evidence.
    confirmed = agree and accounts == {bank.method}
    possible = agree and len(accounts) != 1

  redemption = _redemption(row, bank)
  withdrawal = bank.kind == "支付机构提现"
  if (
    confirmed
    and (bank.kind != "基金赎回" or redemption)
    and (not withdrawal or row.kind == "零钱提现")
    and (
      compatible or redemption and channel == "other" or withdrawal and channel == "wechat"
    )
  ):
    return "match"
  return "possible" if possible and (compatible or redemption) else None


def _manual_compatible(
  row: BillRow,
  bank: BillRow,
  methods: dict[str, int],
  funding: int | None = None,
) -> bool:
  if bank.source != "ccb" or ignored(row) or ignored(bank):
    return False
  if row.source == "ccb":
    return flow(row) * flow(bank) < ZERO and _transfer_candidate(row, bank, manual=True)
  payment = PAYMENT_CHANNELS.get(row.method)
  source = payment[0] if payment else row.source
  channel = _channel(bank)
  if (
    row.source not in {"wechat", "alipay", "meituan"}
    or flow(row) * flow(bank) <= ZERO
    or (channel not in {"", source} and not (channel == "other" and _redemption(row, bank)))
  ):
    return False
  if not row.method and row.transfer:
    return True
  if row.source == "meituan" and source != row.source:
    return funding is not None and funding == methods.get(bank.method)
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


def payment_matches(pairs: Collection[tuple[int, int]]) -> Iterator[set[tuple[int, int]]]:
  """All pairs sharing a statement row describe one indivisible payment."""
  by_row: defaultdict[int, set[tuple[int, int]]] = defaultdict(set)
  for pair in pairs:
    for row in pair:
      by_row[row].add(pair)

  for bank, _ in sorted(pairs):
    if bank not in by_row:
      continue
    payment = set()
    pending = {bank}
    while pending:
      for pair in by_row.pop(pending.pop(), ()):
        if pair not in payment:
          payment.add(pair)
          pending.update(pair)
    yield payment


def manual_groups(
  items: dict[int, Item],
  pairs: set[tuple[int, int]],
  methods: dict[str, int],
  funding: dict[int, int],
  accounts: set[str],
) -> list[Group]:
  result = []
  for payment in payment_matches(pairs):
    banks = {bank for bank, _ in payment}
    providers = {provider for _, provider in payment}
    if banks & providers or (banks | providers) - items.keys():
      raise ValueError("指定的证据重复或不属于本账簿")
    if len(banks) > 1 and len(providers) > 1:
      raise ValueError("请指定一对一、一对多或多对一的对应流水")
    bank_items = sorted(
      (items[identity] for identity in banks), key=lambda item: item.order
    )
    primary = sorted(
      (items[identity] for identity in providers), key=lambda item: item.order
    )
    bank_transfer = primary[0].row.source == "ccb"
    if any((item.row.source == "ccb") != bank_transfer for item in primary):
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


def _allocate(options: MatchOptions, used: set[int]) -> list[tuple[Item, Item, bool]]:
  """Assign identical candidate sets only when the counts agree on both sides."""
  groups: defaultdict[tuple[Item, ...], list[Item]] = defaultdict(list)
  for requests, candidates in options:
    pending = [item for item in requests if item.id not in used]
    if pending and candidates:
      free = (bank for bank in candidates if bank.id not in used)
      groups[tuple(sorted(free, key=lambda bank: bank.order))].extend(pending)
  owners = Counter(bank.id for choices in groups for bank in choices)
  pairs = []
  for choices, requests in groups.items():
    if len(choices) == len(requests) and all(owners[b.id] == 1 for b in choices):
      requests.sort(key=lambda item: item.order)
      for item, bank in zip(requests, choices, strict=True):
        pairs.append((item, bank, len(requests) > 1))
        used.update((item.id, bank.id))
  return pairs


def _time(item: Item) -> datetime:
  return datetime.fromisoformat(item.row.at)


def _combined(
  candidates: MatchOptions,
  index: BankIndex,
  methods: dict[str, int],
  used: set[int],
  together: Together,
) -> tuple[list[Group], set[int]]:
  windows: defaultdict[tuple[str, str], list[Item]] = defaultdict(list)
  for batch, choices in candidates:
    row = batch[0].row
    if row.source == "alipay" and all(bank.id in used for bank in choices):
      windows[row.day, row.method].extend(
        item for item in batch if item.id not in used and item.row.direction == "支出"
      )
  options = []
  uses: Counter[int] = Counter()
  for rows in windows.values():
    rows.sort(key=lambda item: item.order)
    for start, item in enumerate(rows):
      parts = [item]
      for other in rows[start + 1 : start + 3]:
        if abs(_time(item) - _time(other)) > timedelta(minutes=1):
          break
        parts = [*parts, other]
        total = sum((flow(part.row) for part in parts), ZERO)
        banks = [
          bank
          for bank in index.get((item.row.day, total), [])
          if bank.id not in used
          and _bank_match(item.row, bank.row, methods) == "match"
          and all(together(part, bank) for part in parts)
        ]
        if banks:
          options.append((parts, banks))
          uses.update(candidate.id for candidate in [*parts, *banks])
  return [
    Group(parts, banks, inferred={"合并扣款"} | _bank_inference(banks[0]))
    for parts, banks in options
    if len(banks) == 1 and all(uses[item.id] == 1 for item in [*parts, *banks])
  ], set(uses)


def _merchants(
  groups: list[Group],
  merchants: Collection[list[Item]],
  methods: dict[str, int],
  together: Together,
  independent: set[int],
) -> list[Group]:
  if not merchants:
    return []
  banks: defaultdict[tuple[str, Decimal], list[tuple[Item, BillRow]]] = defaultdict(list)
  payments: defaultdict[tuple[str, Decimal], list[Item]] = defaultdict(list)
  owners = {}
  for group in groups:
    # A bank debit and its platform record identify the same payment.
    # A shared debit alone cannot identify any one order.
    first = group.primary[0]
    if first.row.source == "meituan":
      continue
    for item in group.primary:
      row = item.row
      owners[item.id] = group
      if row.source == "ccb":
        banks[row.day, flow(row)].append((item, row))
      elif "美团" in (row.name + row.party + row.kind):
        payments[row.source, flow(row)].append(item)
    if len(group.primary) == 1 and group.bank and first.row.source != "ccb":
      debit = group.bank[0].row
      banks[debit.day, flow(debit)].append((first, debit))
  for entries in payments.values():
    entries.sort(key=_time)

  candidates: MatchOptions = []
  for batch in merchants:
    detail = batch[0]
    row = detail.row
    payment = PAYMENT_CHANNELS.get(row.method)
    if payment is None:
      matches = [
        item
        for item, debit in banks[row.day, flow(row)]
        if _bank_match(row, debit, methods) == "match"
      ]
    else:
      source, window = payment
      entries = payments[source, flow(row)]
      when = _time(detail)

      def offset(item: Item) -> timedelta:
        return _time(item) - when

      start = bisect_left(entries, -window, key=offset)
      stop = bisect_right(entries, window, lo=start, key=offset)
      matches = entries[start:stop]
    eligible = [
      item
      for item in matches
      if together(detail, item)
      and all(together(detail, bank) for bank in owners[item.id].bank)
    ]
    candidates.append((batch, eligible))
  attached: set[int] = set()
  for detail, primary, inferred in _allocate(candidates, attached):
    group = owners[primary.id]
    group.details[primary.id] = detail
    if group.unclear_transfer and primary.row.kind == "还款" and detail.row.transfer:
      group.pending = ""
      group.unclear_transfer = False
    if primary.row.source == "ccb":
      group.inferred.update(_bank_inference(primary))
    if inferred:
      group.inferred.add("美团同额多候选")
  return [
    Group([item], pending="" if item.id in independent else "美团明细缺少唯一的资金流水")
    for items in merchants
    for item in items
    if item.id not in attached
  ]


def _bank_inference(bank: Item) -> set[str]:
  return {"银行附言缺少渠道佐证"} if not _channel(bank.row) else set()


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
    and "*" in row.bank_peer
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
  coverage: list[tuple[str, str, str]],
  *,
  matches: list[Group] | None = None,
  independent: set[int] | None = None,
  distinct: dict[int, set[int]] | None = None,
  omitted: set[int] | None = None,
) -> list[Group]:
  items = sorted(items, key=lambda item: item.order)
  independent = independent or set()
  groups = []
  fixed = set()
  omitted = omitted or set()
  distinct = distinct or {}

  def together(left: Item, right: Item) -> bool:
    return right.id not in distinct.get(left.id, ())

  for group in matches or ():
    groups.append(replace(group, details=dict(group.details), inferred=set(group.inferred)))
    fixed.update(item.id for item in group.items)

  providers: defaultdict[tuple[PaymentKey, int | None], list[Item]] = defaultdict(list)
  merchants: defaultdict[tuple[PaymentKey, int | None], list[Item]] = defaultdict(list)
  banks, standalone = [], []
  for item in items:
    if item.id in fixed:
      continue
    row = item.row
    if item.id in omitted:
      standalone.append(Group([item], pending="用户选择忽略"))
    elif ignored(row):
      standalone.append(Group([item], pending="无资金变动"))
    elif row.source == "ccb":
      banks.append(item)
    elif row.source == "meituan" and row.method == "美团月付":
      standalone.append(Group([item]))
    elif row.source in {"wechat", "alipay", "meituan"}:
      # Compare equivalent payments once. Pairwise decisions apply to one row only.
      merchant = row.source == "meituan"
      stamp = row.at if merchant and row.method in PAYMENT_CHANNELS else row.day
      key = (stamp, flow(row), row.source, row.kind, row.method, row.transfer, row.mixed)
      batches = merchants if merchant else providers
      batches[key, item.id if item.id in distinct else None].append(item)
  accounts = bank_accounts(coverage, methods)
  counterparts = {bank.id: bank_counterparts(bank.row, accounts, methods) for bank in banks}
  transfers, conflicts = _bank_transfers(banks, items)
  groups.extend(transfers)
  used = {item.id for group in groups for item in group.items}
  bank_index: BankIndex = defaultdict(list)
  banks_by_day: defaultdict[str, list[Item]] = defaultdict(list)
  for bank in banks:
    row = bank.row
    if (
      bank.id not in used
      and not counterparts[bank.id]
      and row.kind not in BANK_ACCOUNT_TRANSFERS
    ):
      bank_index[row.day, flow(row)].append(bank)
      banks_by_day[row.day].append(bank)

  def same_funds(row: BillRow) -> list[Item]:
    amount = flow(row)
    matches_today = bank_index.get((row.day, amount), [])
    if not row.kind.startswith(CCB_REDEMPTIONS):
      return matches_today
    day = date.fromisoformat(row.day)
    return [
      *matches_today,
      *(
        bank
        for delay in range(1, 8)
        for bank in bank_index.get(((day + timedelta(days=delay)).isoformat(), amount), [])
        if _redemption(row, bank.row)
      ),
    ]

  candidates: MatchOptions = []
  explicit: MatchOptions = []
  for batch in providers.values():
    first = batch[0]
    row = first.row
    if row.mixed:
      continue
    choices = [
      bank
      for bank in same_funds(row)
      if together(first, bank) and _bank_match(row, bank.row, methods) == "match"
    ]
    if not row.method and len({bank.row.bank_account for bank in choices}) > 1:
      choices = []
    candidates.append((batch, choices))
    explicit.append((batch, [bank for bank in choices if _channel(bank.row) == row.source]))

  # Explicit channels take precedence over masked bank memos.
  pairs = _allocate(explicit, used)
  pairs.extend(_allocate(candidates, used))
  for item, bank, inferred in pairs:
    reasons = _bank_inference(bank)
    if inferred:
      reasons.add("同日同额多候选")
    if not item.row.method and item.row.transfer:
      reasons.add("钱包充值付款账户由银行流水推断")
    if item.row.day != bank.row.day:
      reasons.add("零钱通赎回跨日到账")
    groups.append(Group([item], [bank], inferred=reasons))
  combined, combined_candidates = _combined(candidates, bank_index, methods, used, together)
  used.update(item.id for group in combined for item in group.items)
  groups.extend(combined)
  conflicts.update(combined_candidates)
  for group in combined:
    first = group.primary[0].row
    total = sum((flow(item.row) for item in group.primary), ZERO)
    conflicts.update(
      bank.id
      for bank in bank_index[first.day, total]
      if bank.id not in used and _bank_match(first, bank.row, methods) is not None
    )
  for batch in providers.values():
    pending_rows = [item for item in batch if item.id not in used]
    if not pending_rows:
      continue
    item = pending_rows[0]
    row = item.row
    possible = {
      bank.id
      for bank in (banks_by_day[row.day] if row.mixed else same_funds(row))
      if bank.id not in used
      and together(item, bank)
      and _bank_match(row, bank.row, methods) is not None
      and (not row.mixed or ZERO < -flow(bank.row) <= -flow(row))
    }
    conflicts.update(possible)
    card = CARD.fullmatch(row.method)
    covered = (
      card
      and card[1] == "建设银行"
      and any(
        (not card[3] or acct.endswith(card[3])) and start <= row.day <= end
        for acct, start, end in coverage
      )
    )
    for item in pending_rows:
      row = item.row
      pending = ""
      if row.mixed:
        pending = "混合支付缺少各账户实扣金额，请用 matches 指定实际银行扣款行"
      elif row.transfer and not row.method:
        pending = (
          "钱包转账缺少明确用途的银行流水，请用 matches 指定，"
          "或确认独立交易后用 funding_accounts 指定实际资金来源"
        )
      elif possible or item.id in conflicts or (covered and item.id not in independent):
        pending = "平台行没有可确定的银行流水，请用 matches 指定对应行"
      elif row.direction in {"/", "不计收支"} and not (
        row.transfer or row.status in {"退款成功", "赔付成功"}
      ):
        pending = "中性交易缺少明确的资金方向"
      groups.append(Group([item], pending=pending))

  for bank in banks:
    if bank.id not in used:
      groups.append(_bank_standalone(bank, counterparts[bank.id], conflicts))
  groups.extend(_merchants(groups, merchants.values(), methods, together, independent))
  groups.extend(standalone)
  return sorted(groups, key=lambda group: group.primary[0].order)
