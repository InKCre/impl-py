from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
import re
from typing import Literal

from .catalog import BookContext, load_book
from .domain import (
  PERIOD,
  Problem,
  definition_issues,
  exact,
  fail,
  is_transfer,
  period_bounds,
)
from .graph import Data, Graph, edge, require_node, resolver, row_id, view
from .ledger import (
  Balance,
  Entry,
  add_party_totals,
  balances,
  chained_reversals,
  entries,
  headers,
)
from .monthly import SUMMARY, DateRange, cash_legs, period_coverage


def canonical_period(key: str) -> str:
  """Use one key for report snapshots and idempotent retries."""
  return re.sub(r"\A([0-9]{4})(Q[1-4])\Z", r"\1-\2", key)


def window(book: Data, key: str) -> DateRange:
  if PERIOD.fullmatch(key):
    start, end = period_bounds(key)
    return start.isoformat(), end.isoformat()

  match = re.fullmatch(r"([0-9]{4})(?:-Q([1-4]))?", key)
  if not match or not 0 < int(match[1]) < 9999:
    fail("period", "use YYYY-MM, YYYY-Q1 through YYYY-Q4, or YYYY")
  year = int(match[1])
  first = book["fiscal_start_month"] - 1
  months = 12
  if quarter := match[2]:
    first += (int(quarter) - 1) * 3
    months = 3

  def month_start(offset: int) -> date:
    years, month = divmod(offset, 12)
    return date(year + years, month + 1, 1)

  start = month_start(first)
  end = month_start(first + months) - timedelta(days=1)
  return start.isoformat(), end.isoformat()


def selected(rule: Data, account: Data) -> bool:
  code = account["code"]
  return (rule["open_items"] is None or account["open_items"] == rule["open_items"]) and (
    account["category"] in rule["categories"]
    or code in rule["accounts"]
    or code.startswith(tuple(rule["prefixes"]))
    or any(first <= code <= last for first, last in rule["ranges"])
  )


def party_accounts(definition: Data, accounts: dict[int, Data]) -> set[int]:
  rules = [
    rule
    for spec in definition["rows"]
    for rule in spec["rules"]
    if rule["metric"].startswith("party_")
  ]
  return {
    identity
    for identity, account in accounts.items()
    if any(selected(rule, account) for rule in rules)
  }


def posting_source(doc: Data, line: Data, evidence: list[int]) -> Data:
  return {
    "transaction_id": doc["id"],
    "posting_id": line["id"],
    "account_id": line["account_id"],
    "evidence": evidence,
  }


@dataclass
class ReportDetails:
  parties: defaultdict[int, defaultdict[int | None, Fraction]] = field(
    default_factory=lambda: defaultdict(lambda: defaultdict(Fraction))
  )
  flows: defaultdict[str | None, Fraction] = field(
    default_factory=lambda: defaultdict(Fraction)
  )
  flow_trace: list[tuple[int, str | None, Fraction]] = field(default_factory=list)
  unclassified_count: int = 0

  def apply(
    self,
    rules: list[tuple["Amount", str, int]],
    identity: int,
    balance: Balance,
    posting: int | None = None,
    party: int | None = None,
  ) -> None:
    """Apply the same rules to a balance or to one posting contributing to it."""
    for amount, metric, sign in rules:
      if metric in {"party_debit", "party_credit"}:
        # Select a party by its total balance, even when explaining a single posting.
        direction = 1 if metric == "party_debit" else -1
        if posting is None:
          value = sum(
            (v for v in self.parties[identity].values() if v * direction > 0), Fraction()
          )
        elif self.parties[identity][party] * direction > 0:
          value = balance.closing
        else:
          continue
      else:
        value = getattr(balance, metric)
      amount.add(value * sign, posting)

  def add_flow(self, code: str | None, value: Fraction, count: int = 1) -> None:
    self.flows[code] += value
    if code is None:
      self.unclassified_count += count


async def collect_details(
  graph: Graph,
  context: BookContext,
  definition: Data,
  spans: list[tuple[str, str]],
  *,
  trace: bool,
) -> tuple[dict[tuple[str, str], ReportDetails], list[Entry]]:
  accounts = context.accounts
  party_ids = party_accounts(definition, accounts)
  cash_ids = {identity for identity, account in accounts.items() if account["cash"]}
  codes = {code for row in definition["rows"] for code in row["cash_flows"]}

  def flow_code(account: int | None, override: str | None) -> str | None:
    code = override or (accounts[account]["cash_flow"] if account is not None else None)
    return code if code in codes else None

  details = {span: ReportDetails() for span in spans}
  history: list[Entry] = []
  cash_fallback: dict[DateRange, list[DateRange]] = {}
  if definition["kind"] == "cash-flow" and cash_ids:
    for span, data in details.items():
      periods, raw = (
        ([], [span])
        if trace
        else period_coverage(context.periods, *span, cash_ids=cash_ids)
      )
      if raw:
        cash_fallback[span] = raw
      for period in periods:
        for identity, override, value, count in period[SUMMARY].get("flows", []):
          code = flow_code(identity, override)
          data.add_flow(code, Fraction(value), count)

  needs_opening = trace or bool(party_ids)
  if not needs_opening and not cash_fallback:
    return details, history
  docs = await headers(
    graph,
    context.settings["id"],
    end=max(end for _, end in spans),
    ranges=None
    if needs_opening
    else {item for raw in cash_fallback.values() for item in raw},
  )
  async for doc, lines, evidence in entries(
    graph, docs, evidence=trace, dimensions=needs_opening
  ):
    if trace:
      history.append((doc, lines, evidence))
    day = doc["date"]
    for (start, end), data in details.items():
      if day > end:
        continue
      if party_ids:
        add_party_totals(data.parties, lines, party_ids)
      if any(first <= day <= last for first, last in cash_fallback.get((start, end), ())):
        for line, value, account, override in cash_legs(
          lines, cash_ids, transfer=is_transfer(doc)
        ):
          code = flow_code(account, override)
          data.add_flow(code, value)
          if trace:
            data.flow_trace.append((line["id"], code, value))
  return details, history


@dataclass
class Amount:
  """A report line and the postings that explain its value."""

  value: Fraction = Fraction()
  postings: dict[int, Fraction] = field(default_factory=dict)

  def add(self, value: Fraction, posting: int | None = None) -> None:
    if posting is None:
      self.value += value
    elif value:
      self.postings[posting] = self.postings.get(posting, 0) + value

  def include(self, other: "Amount", sign: int) -> None:
    self.value += sign * other.value
    for identity, value in other.postings.items():
      self.add(sign * value, identity)

  def trace(self, sources: dict[int, Data]) -> list[Data]:
    return [
      {**sources[identity], "amount": exact(value)}
      for identity, value in self.postings.items()
      if value
    ]


async def build_report(  # noqa: PLR0913
  graph: Graph,
  context: BookContext,
  definition: Data,
  key: str,
  span: tuple[str, str],
  history: list[Entry],
  details: ReportDetails,
  *,
  trace: bool = False,
) -> Data:
  start, end = span
  kind = definition["kind"]
  settings = context.settings
  book = settings["id"]
  accounts = context.accounts
  summary = await balances(graph, book, start, end, periods=context.periods)
  closing = defaultdict(Fraction)
  movement = defaultdict(Fraction)
  earned = defaultdict(Fraction)
  relevant: set[int] = set()
  coverage = defaultdict(Counter)
  flow_by_code = details.flows
  rules: defaultdict[int, list[tuple[Amount, str, int]]] = defaultdict(list)
  flows: defaultdict[str | None, list[tuple[Amount, int]]] = defaultdict(list)
  amounts: dict[str, Amount] = {}
  rows: list[Data] = []
  builtins: defaultdict[str, Amount] = defaultdict(Amount)
  for spec in definition["rows"]:
    name = spec["key"]
    amount = amounts[name] = builtins[spec["builtin"]] if spec["builtin"] else Amount()
    used: set[int] = set()
    for rule in spec["rules"]:
      metric = rule["metric"]
      if kind == "income-statement":
        metric = "income_movement" if metric == "closing" else f"income_{metric}"
      for identity, account in accounts.items():
        if selected(rule, account):
          used.add(identity)
          rules[identity].append((amount, metric, rule["sign"]))
          if not spec["supplemental"]:
            coverage[identity][metric if metric.startswith("party_") else "normal"] += 1
    for code in spec["cash_flows"]:
      flows[code].append((amount, spec["cash_sign"]))
    rows.append(dict(key=name, label=spec["label"], value=None, accounts=sorted(used)))
  if kind == "cash-flow" and "unclassified" not in builtins:
    fallback = "__unclassified__"
    suffix = 1
    while fallback in amounts:
      suffix += 1
      fallback = f"__unclassified__{suffix}"
    amounts[fallback] = builtins["unclassified"]
    rows.append(dict(key=fallback, label="未归类现金流", value=None, accounts=[]))

  if "unclassified" in builtins:
    flows[None].append((builtins["unclassified"], 1))

  cash_open = cash_close = Fraction()
  for identity, account in accounts.items():
    balance = summary[identity]
    category = account["category"]
    end_balance = balance.closing
    closing[category] += end_balance
    movement[category] += end_balance - balance.opening
    earned[category] += balance.income_movement
    if kind == "trial-balance":
      name = f"account-{identity}"
      amounts[name] = Amount()
      rules[identity].append((amounts[name], "closing", 1))
      label = f"{account['code']} {account['name']}"
      rows.append(
        dict(key=name, label=label, value=None, accounts=[identity], **balance.json())
      )
    if account["cash"]:
      cash_open += balance.opening
      cash_close += end_balance
      for metric in ("opening", "closing"):
        if amount := builtins.get(f"{metric}_cash"):
          rules[identity].append((amount, metric, 1))
    if category in {"income", "expense"}:
      if "earnings" in builtins:
        rules[identity].append((builtins["earnings"], "closing", -1))
      if kind == "income-statement" and balance.income_movement:
        relevant.add(identity)
    elif kind == "balance-sheet" and end_balance:
      relevant.add(identity)
    if targets := rules.get(identity):
      details.apply(targets, identity, balance)

  assets = closing["asset"] + closing["cost"]
  liabilities = -closing["liability"]
  equity = -closing["equity"]
  unclosed_profit = -closing["income"] - closing["expense"]
  profit = -earned["income"] - earned["expense"]
  equity_change = -movement["equity"] - movement["income"] - movement["expense"]
  other_equity_change = -earned["equity"]
  sources: dict[int, Data] = {}
  for doc, lines, evidence in history:
    if doc["date"] > end:
      continue
    for line in lines:
      identity, posting = line["account_id"], line["id"]
      sources[posting] = posting_source(doc, line, evidence)
      if targets := rules.get(identity):
        share = Balance()
        share.add(
          line["side"],
          Fraction(line["base_value"]),
          opening=doc["date"] < start,
          transfer=is_transfer(doc),
        )
        details.apply(
          targets,
          identity,
          share,
          posting,
          line["dimensions"].get("party"),
        )
  for code, targets in flows.items():
    for amount, sign in targets:
      amount.add(sign * flow_by_code[code])
  for posting, code, value in details.flow_trace:
    for amount, sign in flows.get(code, ()):
      amount.add(sign * value, posting)
  for spec in definition["rows"]:
    for reference, sign in spec["terms"].items():
      amounts[spec["key"]].include(amounts[reference], sign)
  for row in rows:
    row["value"] = exact(amounts[row["key"]].value)

  if kind == "balance-sheet":
    relevant.update(
      key for key, amounts in details.parties.items() if any(amounts.values())
    )
  mapping_issues = []
  for identity in sorted(relevant):
    counts = coverage[identity]
    if counts != {"normal": 1} and counts != {"party_debit": 1, "party_credit": 1}:
      mapping_issues.append(
        {
          "account_id": identity,
          "code": accounts[identity]["code"],
          "balance": exact(summary[identity].closing),
          "matches": dict(counts),
        }
      )
  duplicate_flows = sorted(
    code
    for code, targets in flows.items()
    if code is not None and len(targets) > 1 and flow_by_code[code]
  )
  checks = [
    check("accounting_equation", assets - liabilities - equity - unclosed_profit),
    check("profit_equity", profit + other_equity_change - equity_change),
    check("account_mapping", 0, problems=mapping_issues),
    check("base_trial_balance", sum(value.closing for value in summary.values())),
  ]
  if kind == "cash-flow":
    checks.append(
      check("cash_reconciliation", sum(flow_by_code.values()) - (cash_close - cash_open))
    )
    checks.append(
      check(
        "cash_categories",
        flow_by_code[None],
        duplicate_codes=duplicate_flows,
        unclassified=exact(flow_by_code[None]),
        unclassified_count=details.unclassified_count,
      )
    )
  totals = {name: amounts[k].value for name, k in definition.get("totals", {}).items()}
  if "assets" in totals and "liabilities_and_equity" in totals:
    checks.append(
      check(
        "reported_accounting_equation", totals["assets"] - totals["liabilities_and_equity"]
      )
    )
  if {"liabilities", "equity", "liabilities_and_equity"} <= totals.keys():
    checks.append(
      check(
        "reported_liabilities_and_equity",
        totals["liabilities"] + totals["equity"] - totals["liabilities_and_equity"],
      )
    )
  facts = {
    "equity": equity + unclosed_profit,
    "profit": profit,
    "cash_open": cash_open,
    "cash_net": cash_close - cash_open,
    "cash_close": cash_close,
  }
  for name in sorted(totals.keys() & facts.keys()):
    checks.append(check(f"reported_{name}", totals[name] - facts[name]))
  report: Data = {
    "book": {
      "id": book,
      "name": settings["name"],
      "entity": settings["entity"],
      "base_currency_id": settings["base_currency_id"],
    },
    "definition": {
      field: definition.get(field)
      for field in ("id", "key", "name", "kind", "version", "origin")
    },
    "period": key,
    "start": start,
    "end": end,
    "rows": rows,
    "checks": checks,
    "can_issue": all(item["ok"] for item in checks),
    "reconciliation": {
      "assets": exact(assets),
      "liabilities": exact(liabilities),
      "equity_including_profit": exact(equity + unclosed_profit),
      "profit": exact(profit),
      "equity_change": exact(equity_change),
      "cash_change": exact(cash_close - cash_open),
    },
  }
  if trace:
    report["trace"] = {key: amount.trace(sources) for key, amount in amounts.items()}
  return report


def check(key: str, difference: Fraction | int, **details) -> Data:
  issues = any(
    details.get(field) for field in ("problems", "duplicate_codes", "unclassified_count")
  )
  return {
    "key": key,
    "ok": not difference and not issues,
    "difference": exact(Fraction(difference)),
    **details,
  }


def comparison_window(mode: str, start: str, end: str, fiscal_month: int, *, annual: bool):
  first = date.fromisoformat(start)
  year = first.year - (first.month < fiscal_month)
  if year <= 0:
    return None
  fiscal_start = date(year, fiscal_month, 1)
  if mode == "fiscal-flow" and not annual:
    return "本年累计金额", fiscal_start.isoformat(), end
  if fiscal_start == date.min:
    return None
  prior_end = (fiscal_start - timedelta(days=1)).isoformat()
  if mode == "fiscal-opening":
    return "年初余额", prior_end[:8] + "01", prior_end
  if year == 1:
    return None
  return "上年金额", date(year - 1, fiscal_month, 1).isoformat(), prior_end


async def preview(
  graph: Graph, book: int, identity: int, period: str, *, trace: bool = False
):
  context = await load_book(graph, book, ids=(identity,))
  definition = view(require_node(context.nodes, identity, "report_definition", book).block)
  if problems := definition_issues(definition["kind"], definition["rows"]):
    raise Problem(422, *problems)
  period = canonical_period(period)
  span = window(context.settings, period)
  mode = definition.get("comparison")
  annual = len(period) == 4
  compared = (
    comparison_window(mode, *span, context.settings["fiscal_start_month"], annual=annual)
    if mode
    else None
  )
  spans = [span]
  if compared and compared[1:] != span:
    spans.append(compared[1:])

  details, history = await collect_details(graph, context, definition, spans, trace=trace)

  async def render(period_span: DateRange) -> Data:
    return await build_report(
      graph,
      context,
      definition,
      period,
      period_span,
      history,
      details[period_span],
      trace=trace,
    )

  report = await render(span)
  if chained := await chained_reversals(graph, book, span[1]):
    repair = "rebuild the monthly summary of each period listed"
    report["checks"].append(check("chained_reversals", 0, problems=chained, message=repair))
    report["can_issue"] = False
  if not mode:
    return report
  if mode == "fiscal-opening":
    report["value_label"] = "期末余额"
  elif annual:
    report["value_label"] = "本年累计金额"
  else:
    report["value_label"] = "本季金额" if "-Q" in period else "本月金额"
  if compared is None:
    return report
  label, first, last = compared
  other = report if (first, last) == span else await render((first, last))
  totals = {row["key"]: row["value"] for row in other["rows"]}
  for row in report["rows"]:
    row["comparison"] = totals[row["key"]]
  report["comparison"] = {"label": label, "start": first, "end": last}
  if trace:
    report["comparison_trace"] = other["trace"]
  if other is not report:
    report["checks"].extend({**item, "scope": "comparison"} for item in other["checks"])
    report["can_issue"] = report["can_issue"] and other["can_issue"]
  return report


async def issued_report(graph: Graph, book: int, identity: int) -> Data:
  return view(await graph.block(identity, "report", book))


RECEIPT_FIELDS = ("issued_at", "period", "definition")


def issue_receipt(report: Data) -> Data:
  return {key: report[key] for key in ("id", *RECEIPT_FIELDS)}


async def issued_reports(graph: Graph, book: int, period: str) -> list[Data]:
  """Return receipts newest first, without copying the saved voucher traces."""
  period = canonical_period(period)
  window(view(await graph.block(book, "book")), period)
  receipts = await graph.uow.blocks.incoming_json_fields(
    book,
    edge("book"),
    resolver("report"),
    filters=(("period", "eq", period),),
    fields=RECEIPT_FIELDS,
  )
  receipts.reverse()
  return receipts


async def issue_report(
  graph: Graph,
  book: int,
  identity: int,
  period: str,
  *,
  previous: int | None | Literal["any"] = "any",
) -> Data:
  report = await preview(graph, book, identity, period, trace=True)
  if not report["can_issue"]:
    fail("report", "report checks must pass before issuing", 409, checks=report["checks"])
  # REST can replay by Idempotency-Key. Programs instead name the issue they reviewed.
  if previous != "any":
    receipts = await issued_reports(graph, book, report["period"])
    latest = next(
      (item["id"] for item in receipts if item["definition"]["id"] == identity), None
    )
    if previous != latest:
      fail(
        "previous", "check the latest issued report before reissuing", 409, latest=latest
      )
  report["issued_at"] = datetime.now(UTC).isoformat()
  record = await graph.add("report", report)
  await graph.links(
    [(row_id(record), book, "book"), (row_id(record), identity, "report_definition")]
  )
  return {"id": row_id(record), **report}
