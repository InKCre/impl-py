from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from .catalog import BookContext, load_book
from .domain import (
  Problem,
  definition_issues,
  exact,
  fail,
  is_transfer,
  period_bounds,
  signed,
)
from .graph import Data, Graph, require_node, row_id, view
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


def window(book: Data, key: str) -> tuple[str, str]:
  if len(key) == 4 and key.isascii() and key.isdigit() and 0 < int(key) < 9999:
    year, month = int(key), book["fiscal_start_month"]
    start = date(year, month, 1)
    last_month = 12 if month == 1 else month - 1
    last_year = year if month == 1 else year + 1
    _, end = period_bounds(f"{last_year:04d}-{last_month:02d}")
  else:
    start, end = period_bounds(key)
  return start.isoformat(), end.isoformat()


def selected(rule: Data, account: Data) -> bool:
  code = account["code"]
  return (rule["open_items"] is None or account["open_items"] == rule["open_items"]) and (
    account["category"] in rule["categories"]
    or code in rule["accounts"]
    or code.startswith(tuple(rule["prefixes"]))
    or any(first <= code <= last for first, last in rule["ranges"])
  )


def metric_value(
  metric: str,
  kind: str,
  data: Balance,
  parties: Iterable[tuple[Fraction, Fraction]],
) -> Fraction:
  """Measure an account, or one posting's share of it when tracing.

  Each party entry pairs the party's whole balance, which decides whether it counts,
  with the amount to include.
  """
  if metric in {"party_debit", "party_credit"}:
    direction = 1 if metric == "party_debit" else -1
    return sum(
      (amount for balance, amount in parties if balance * direction > 0), Fraction()
    )
  if kind == "income-statement":
    metric = "income_movement" if metric == "closing" else f"income_{metric}"
  return getattr(data, metric)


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
  flow_trace: list[tuple[Data, str | None, Fraction]] = field(default_factory=list)
  unclassified_count: int = 0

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
            data.flow_trace.append((posting_source(doc, line, evidence), code, value))
  return details, history


class RowSources:
  """Reverse index for applying a row's calculation to its supporting postings."""

  def __init__(self) -> None:
    self.accounts: defaultdict[int, list[tuple[str, Data]]] = defaultdict(list)
    self.builtins: defaultdict[str, list[str]] = defaultdict(list)
    self.flows: defaultdict[str, list[tuple[str, int]]] = defaultdict(list)


def report_row(
  key: str, label: str, value: Fraction, accounts: Iterable[int] = (), **fields: str
) -> Data:
  return {
    "key": key,
    "label": label,
    "value": exact(value),
    "accounts": sorted(accounts),
    **fields,
  }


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
  # One account contributes to both its category and, independently, cash.
  closing = defaultdict(Fraction)
  movement = defaultdict(Fraction)
  earned = defaultdict(Fraction)
  relevant: set[int] = set()
  cash_open = cash_close = Fraction()
  for identity, account in accounts.items():
    balance = summary[identity]
    category = account["category"]
    end_balance = balance.closing
    activity = balance.income_movement
    closing[category] += end_balance
    movement[category] += end_balance - balance.opening
    earned[category] += activity
    if account["cash"]:
      cash_open += balance.opening
      cash_close += end_balance
    if category in {"income", "expense"}:
      if kind == "income-statement" and activity:
        relevant.add(identity)
    elif kind == "balance-sheet" and end_balance:
      relevant.add(identity)

  assets = closing["asset"] + closing["cost"]
  liabilities = -closing["liability"]
  equity = -closing["equity"]
  unclosed_profit = -closing["income"] - closing["expense"]
  profit = -earned["income"] - earned["expense"]
  equity_change = -movement["equity"] - movement["income"] - movement["expense"]
  other_equity_change = -earned["equity"]
  parties = details.parties
  flow_by_code = details.flows

  known: dict[str, Fraction] = {}
  rows: list[Data] = []
  coverage = defaultdict(Counter)
  sources = RowSources()
  builtins = {
    "earnings": unclosed_profit,
    "unclassified": flow_by_code[None],
    "opening_cash": cash_open,
    "closing_cash": cash_close,
  }
  if kind == "trial-balance":
    for identity, account in accounts.items():
      balance = summary[identity]
      rows.append(
        report_row(
          f"account-{identity}",
          f"{account['code']} {account['name']}",
          balance.closing,
          (identity,),
          **balance.json(),
        )
      )
  for spec in definition["rows"]:
    value = Fraction()
    used: set[int] = set()
    for rule in spec["rules"]:
      for identity, account in accounts.items():
        if selected(rule, account):
          metric = rule["metric"]
          value += rule["sign"] * metric_value(
            metric,
            kind,
            summary[identity],
            ((balance, balance) for balance in parties[identity].values()),
          )
          used.add(identity)
          if trace:
            sources.accounts[identity].append((spec["key"], rule))
          if not spec["supplemental"]:
            coverage[identity][metric if metric.startswith("party_") else "normal"] += 1
    for reference, sign in spec["terms"].items():
      value += sign * known[reference]
    for code in spec["cash_flows"]:
      sign = spec["cash_sign"]
      value += sign * flow_by_code[code]
      sources.flows[code].append((spec["key"], sign))
    if builtin := spec["builtin"]:
      value += builtins[builtin]
      sources.builtins[builtin].append(spec["key"])
    known[spec["key"]] = value
    rows.append(report_row(spec["key"], spec["label"], value, used))

  if kind == "balance-sheet":
    relevant.update(key for key, amounts in parties.items() if any(amounts.values()))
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
    for code, targets in sources.flows.items()
    if len(targets) > 1 and flow_by_code[code]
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
    if not sources.builtins["unclassified"]:
      fallback = "__unclassified__"
      suffix = 1
      while fallback in known:
        suffix += 1
        fallback = f"__unclassified__{suffix}"
      sources.builtins["unclassified"].append(fallback)
      rows.append(report_row(fallback, "未归类现金流", flow_by_code[None]))
  totals = {name: known[key] for name, key in definition.get("totals", {}).items()}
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
    report["trace"] = trace_rows(definition, report, accounts, sources, details, history)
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


def trace_rows(  # noqa: PLR0913
  definition: Data,
  report: Data,
  accounts: dict[int, Data],
  sources: RowSources,
  details: ReportDetails,
  history: list[Entry],
) -> dict:
  kind = definition["kind"]
  start, end = report["start"], report["end"]
  base_rows: defaultdict[str, dict[int, Data]] = defaultdict(dict)
  builtins = sources.builtins
  cash = {i for i, row in accounts.items() if row["cash"]}
  earnings = {i for i, row in accounts.items() if row["category"] in {"income", "expense"}}

  def record(key: str, posting: Data, value: Fraction) -> None:
    if not value:
      return
    rows = base_rows[key]
    if entry := rows.get(posting["posting_id"]):
      entry["amount"] += value
    else:
      rows[posting["posting_id"]] = {**posting, "amount": value}

  for doc, lines, evidence in history:
    if doc["date"] > end:
      continue
    opening = doc["date"] < start
    for line in lines:
      identity = line["account_id"]
      posting = posting_source(doc, line, evidence)
      if kind == "trial-balance":
        record(f"account-{identity}", posting, signed(line))
      if rules := sources.accounts.get(identity):
        share = Balance()
        share.add(
          line["side"],
          Fraction(line["base_value"]),
          opening=opening,
          transfer=is_transfer(doc),
        )
        party = (details.parties[identity][line["dimensions"].get("party")], signed(line))
        for key, rule in rules:
          value = metric_value(rule["metric"], kind, share, (party,))
          record(key, posting, rule["sign"] * value)
      if identity in earnings:
        for key in builtins["earnings"]:
          record(key, posting, -signed(line))
      if identity in cash:
        for key in builtins["closing_cash"]:
          record(key, posting, signed(line))
        if opening:
          for key in builtins["opening_cash"]:
            record(key, posting, signed(line))
  for posting, code, value in details.flow_trace:
    if code is None:
      for key in builtins["unclassified"]:
        record(key, posting, value)
    else:
      for key, sign in sources.flows[code]:
        record(key, posting, value * sign)
  for spec in definition["rows"]:
    for reference, sign in spec["terms"].items():
      for entry in base_rows[reference].values():
        record(spec["key"], entry, sign * entry["amount"])
  result: dict[str, list[Data]] = {}
  for row in report["rows"]:
    key = row["key"]
    result[key] = [item for item in base_rows.pop(key, {}).values() if item["amount"]]
    for item in result[key]:
      item["amount"] = exact(item["amount"])
  return result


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
  report["value_label"] = (
    "期末余额" if mode == "fiscal-opening" else "本年累计金额" if annual else "本月金额"
  )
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


async def issue_report(graph: Graph, book: int, identity: int, period: str) -> Data:
  report = await preview(graph, book, identity, period, trace=True)
  if not report["can_issue"]:
    fail("report", "report checks must pass before issuing", 409, checks=report["checks"])
  record = await graph.add(
    "report",
    {
      **report,
      "issued_at": datetime.now(UTC).isoformat(),
    },
  )
  await graph.links(
    [(row_id(record), book, "book"), (row_id(record), identity, "report_definition")]
  )
  return {"id": row_id(record), **report}
