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
  add_balance,
  add_party_totals,
  balances,
  chained_reversals,
  draft_balances,
  entries,
  headers,
  select_drafts,
  voucher_activity,
  voucher_scope,
)
from .monthly import SUMMARY, DateRange, cash_legs, period_coverage
from .migration import (
  OpeningTrial,
  PriorYearComparison,
  fiscal_start_for,
  opening_amounts,
  opening_metadata,
  require_source,
  validate_opening,
)
from .report_rules import check, official_line_numbers, row_semantics, statutory_checks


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


def posting_source(doc: Data, line: Data, evidence: list[int]) -> Data:
  return {
    "transaction_id": doc["id"],
    "posting_id": line["id"],
    "account_id": line["account_id"],
    "evidence": evidence,
  }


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


def financial_expense_rules(
  definition: Data, accounts: dict[int, Data]
) -> dict[int, list[Data]]:
  """Built-in supplemental detail for the previously empty official interest row."""
  if definition["kind"] != "income-statement" or "19" not in official_line_numbers(
    definition
  ):
    return {}
  rows = {row["key"]: row for row in definition["rows"]}
  interest = rows.get("19")
  if not interest or any(
    interest.get(key) for key in ("rules", "terms", "builtin", "cash_flows")
  ):
    return {}
  rules = rows.get("18", {}).get("rules", [])
  return {
    identity: matches
    for identity, account in accounts.items()
    if account["category"] == "expense"
    and (matches := [rule for rule in rules if selected(rule, account)])
  }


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
  interest: Amount = field(default_factory=Amount)
  financial_unclassified: list[Data] = field(default_factory=list)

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

  def add_financial(
    self, entry: Entry, rules: dict[int, list[Data]], *, trace: bool
  ) -> None:
    doc, lines, _ = entry
    if is_transfer(doc):
      return
    for line in lines:
      identity = line["account_id"]
      if identity not in rules or line.get("financial_expense") == "other":
        continue
      balance = Balance()
      balance.add(line["side"], Fraction(line["base_value"]), opening=False, transfer=False)
      value = sum(
        (
          rule["sign"] * getattr(balance, income_metric(rule["metric"]))
          for rule in rules[identity]
        ),
        Fraction(),
      )
      if line.get("financial_expense") == "interest":
        self.interest.add(value)
        if trace:
          self.interest.add(value, line["id"])
      elif value:
        self.financial_unclassified.append(
          {
            "transaction_id": doc["id"],
            "posting_id": line["id"],
            "account_id": identity,
            "amount": exact(value),
          }
        )

  def add_cash(
    self,
    entry: Entry,
    accounts: dict[int, Data],
    cash_ids: set[int],
    codes: set[str],
    *,
    trace: bool,
  ):
    doc, lines, _ = entry
    for line, value, account, override in cash_legs(
      lines, cash_ids, transfer=is_transfer(doc)
    ):
      code = flow_code(accounts, codes, account, override)
      self.add_flow(code, value)
      if trace:
        self.flow_trace.append((line["id"], code, value))


def income_metric(metric: str) -> str:
  return "income_movement" if metric == "closing" else f"income_{metric}"


def flow_code(
  accounts: dict[int, Data], codes: set[str], account: int | None, override: str | None
):
  code = override or (accounts[account]["cash_flow"] if account is not None else None)
  return code if code in codes else None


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
  financial_rules = financial_expense_rules(definition, accounts)
  cash_ids = {identity for identity, account in accounts.items() if account["cash"]}
  codes = {code for row in definition["rows"] for code in row["cash_flows"]}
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
          data.add_flow(
            flow_code(accounts, codes, identity, override), Fraction(value), count
          )

  needs_opening = trace or bool(party_ids)
  if not needs_opening and not cash_fallback and not financial_rules:
    return details, history
  docs = await headers(
    graph,
    context.settings["id"],
    end=max(end for _, end in spans),
    ranges=None
    if needs_opening
    else (
      {item for raw in cash_fallback.values() for item in raw}
      | (set(spans) if financial_rules else set())
    ),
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
      if financial_rules and day >= start:
        data.add_financial((doc, lines, evidence), financial_rules, trace=trace)
      if any(first <= day <= last for first, last in cash_fallback.get((start, end), ())):
        data.add_cash((doc, lines, evidence), accounts, cash_ids, codes, trace=trace)
  return details, history


def build_report(  # noqa: PLR0913
  context: BookContext,
  definition: Data,
  key: str,
  span: tuple[str, str],
  history: list[Entry],
  details: ReportDetails,
  summary: defaultdict[int, Balance],
  *,
  trace: bool = False,
) -> Data:
  start, end = span
  kind = definition["kind"]
  settings = context.settings
  book = settings["id"]
  accounts = context.accounts
  financial_rules = financial_expense_rules(definition, accounts)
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
    if name == "19" and financial_rules:
      amount.include(details.interest, 1)
      used.update(financial_rules)
    for rule in spec["rules"]:
      metric = rule["metric"]
      if kind == "income-statement":
        metric = income_metric(metric)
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
  for doc, lines, evidence in history if trace else ():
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
  if financial_rules:
    checks.append(
      check("financial_expense_classification", 0, problems=details.financial_unclassified)
    )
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
  checks.extend(
    statutory_checks(definition, {k: amount.value for k, amount in amounts.items()})
  )
  for row in rows:
    row.update(row_semantics(definition, row["key"]))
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


async def archived_comparison(  # noqa: PLR0913
  graph: Graph,
  context: BookContext,
  definition: Data,
  prior_year: PriorYearComparison,
  span: DateRange,
  activity: list[tuple[str, str, int]],
) -> dict[str, str]:
  first, last = span
  opening = definition.get("comparison") == "fiscal-opening"
  if (
    prior_year.period != first[:4] or prior_year.definition_version != definition["version"]
  ):
    fail("prior_year", "archive period and target report definition version must match")
  if any(
    day <= last and (opening or day >= first) and state in {"posted", "draft", "held"}
    for day, state, _ in activity
  ):
    fail("prior_year", "comparison period already contains ledger activity", 409)
  await require_source(graph, context.settings["id"], prior_year.evidence)
  official = official_line_numbers(definition)
  required = official or {row["key"] for row in definition["rows"]}
  if prior_year.rows.keys() != required:
    fail(
      "prior_year.rows",
      "archive must supply exactly the statement rows, including explicit zero values",
      missing=sorted(required - prior_year.rows.keys()),
      unknown=sorted(prior_year.rows.keys() - required),
    )
  amounts = {key: Fraction(value) for key, value in prior_year.rows.items()}
  checks = statutory_checks(definition, amounts)
  for spec in definition["rows"]:
    key, terms = spec["key"], spec["terms"]
    if terms and key in amounts and terms.keys() <= amounts.keys():
      checks.append(
        check(
          f"archive_formula_{key}",
          amounts[key] - sum(sign * amounts[item] for item, sign in terms.items()),
        )
      )
  if failures := [item for item in checks if not item["ok"]]:
    fail("prior_year.rows", "archive statement formulas do not reconcile", checks=failures)
  return {key: exact(value) for key, value in amounts.items()}


async def preview(  # noqa: PLR0913
  graph: Graph,
  book: int,
  identity: int,
  period: str,
  *,
  trace: bool = False,
  include_drafts: bool = False,
  opening_trial: OpeningTrial | None = None,
  prior_year: PriorYearComparison | None = None,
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

  activity = await voucher_activity(graph, book, span[1])
  fiscal_start = fiscal_start_for(span[0], context.settings["fiscal_start_month"])
  if opening_trial is not None:
    if opening_trial.date != fiscal_start:
      fail(
        "opening_trial.date",
        "report opening date must equal the first day of its fiscal year",
        expected=fiscal_start.isoformat(),
      )
    await validate_opening(graph, context, opening_trial, activity, span[0])
  archived = None
  if prior_year is not None:
    if compared is None or not (
      mode == "fiscal-opening" or (mode == "fiscal-flow" and annual)
    ):
      fail(
        "prior_year",
        "prior year archive is used for fiscal opening or annual flow comparisons",
      )
    prior_span = window(context.settings, f"{fiscal_start.year - 1:04d}")
    archived = await archived_comparison(
      graph, context, definition, prior_year, prior_span, activity
    )
  details, history = await collect_details(graph, context, definition, spans, trace=trace)
  selection = await select_drafts(graph, book, span[1]) if include_drafts else None

  async def calculate(current: DateRange) -> Data:
    data = details[current]
    first, last = current
    summary = await balances(graph, book, first, last, periods=context.periods)
    opening = (
      opening_trial
      if opening_trial is not None
      and (
        first >= opening_trial.date.isoformat()
        or (
          mode == "fiscal-opening"
          and opening_trial.date != date.min
          and last == (opening_trial.date - timedelta(days=1)).isoformat()
        )
      )
      else None
    )
    party_ids = party_accounts(definition, context.accounts)

    def apply_opening(sign: int) -> None:
      if opening is None:
        return
      for account, value in opening_amounts(opening).items():
        summary[account].opening += sign * value
      for row in opening.balances:
        if row.account_id in party_ids:
          data.parties[row.account_id][row.party_id] += sign * Fraction(row.balance)

    def opening_difference(result: Data) -> None:
      if opening is None:
        return
      apply_opening(-1)
      baseline = build_report(context, definition, period, current, history, data, summary)
      for row, original in zip(result["rows"], baseline["rows"], strict=True):
        row["opening_trial_difference"] = exact(
          Fraction(row["value"]) - Fraction(original["value"])
        )

    apply_opening(1)
    posted = build_report(
      context,
      definition,
      period,
      current,
      history,
      data,
      summary,
      trace=trace and selection is None,
    )
    if selection is None:
      opening_difference(posted)
      return posted
    financial_rules = financial_expense_rules(definition, context.accounts)
    codes = {code for row in definition["rows"] for code in row["cash_flows"]}
    cash_ids = {
      identity for identity, account in context.accounts.items() if account["cash"]
    }
    for entry in selection.included:
      doc, lines, _ = entry
      if doc["date"] > last:
        continue
      if party_ids:
        add_party_totals(data.parties, lines, party_ids)
      if financial_rules and doc["date"] >= first:
        data.add_financial(entry, financial_rules, trace=trace)
      if definition["kind"] == "cash-flow" and doc["date"] >= first:
        data.add_cash(entry, context.accounts, cash_ids, codes, trace=trace)
    for identity, value in draft_balances(selection.included, first, last).items():
      add_balance(summary[identity], value)
    trial = build_report(
      context,
      definition,
      period,
      current,
      history + selection.included,
      data,
      summary,
      trace=trace,
    )
    for row, base in zip(trial["rows"], posted["rows"], strict=True):
      row["draft_difference"] = exact(Fraction(row["value"]) - Fraction(base["value"]))
    opening_difference(trial)
    return trial

  report = await calculate(span)
  report["scope"] = voucher_scope(activity, context.periods, *span, selection)
  report["scope"]["fiscal_opening_basis"] = (
    "sourced_opening_trial"
    if opening_trial is not None
    else "recorded_history"
    if any(
      day < fiscal_start.isoformat() and state == "posted" for day, state, _ in activity
    )
    else "recorded_movements_only"
  )
  if opening_trial is not None:
    report["scope"]["opening_trial"] = opening_metadata(opening_trial)
    report["scope"]["balance_basis"] = "sourced_opening_trial"
  if chained := await chained_reversals(graph, book, span[1]):
    repair = "rebuild the monthly summary of each period listed"
    report["checks"].append(check("chained_reversals", 0, problems=chained, message=repair))
  if mode == "fiscal-opening":
    report["value_label"] = "期末余额"
  elif mode and annual:
    report["value_label"] = "本年累计金额"
  elif mode:
    report["value_label"] = "本季金额" if "-Q" in period else "本月金额"
  if compared is not None:
    label, first, last = compared
    report["comparison"] = {"label": label, "start": first, "end": last}
    scope = report["comparison_scope"] = voucher_scope(
      activity, context.periods, first, last, selection
    )
    if archived is not None:
      assert prior_year is not None
      if opening_trial is not None and mode == "fiscal-opening":
        other = await calculate((first, last))
        mismatches = [
          {"row": row["key"], "opening": row["value"], "archive": archived[row["key"]]}
          for row in other["rows"]
          if row["key"] in archived
          and Fraction(row["value"]) != Fraction(archived[row["key"]])
        ]
        if mismatches:
          fail(
            "prior_year.rows",
            "archived closing amounts differ from the supplied opening trial",
            problems=mismatches,
          )
      report["prior_year"] = prior_year.model_dump(mode="json")
      report["comparison_basis"] = "sourced_prior_year"
      for row in report["rows"]:
        row["comparison"] = archived.get(row["key"], "0")
    else:
      other = report if (first, last) == span else await calculate((first, last))
      totals = {row["key"]: row for row in other["rows"]}
      opening_comparison = opening_trial is not None and mode == "fiscal-opening"
      relevant = (
        [scope["period"], scope["opening"]]
        if mode == "fiscal-opening"
        else [scope["period"]]
      )
      has_activity = any(counts["posted"] for counts in relevant) or bool(
        selection
        and any(
          doc["date"] <= last and (mode == "fiscal-opening" or doc["date"] >= first)
          for doc, _, _ in selection.included
        )
      )
      report["comparison_basis"] = (
        "sourced_opening_trial"
        if opening_comparison
        else "recorded_activity"
        if has_activity
        else "missing_recorded_activity"
      )
      if opening_comparison:
        assert opening_trial is not None
        scope["opening_trial"] = opening_metadata(opening_trial)
        scope["balance_basis"] = "sourced_opening_trial"
      for row in report["rows"]:
        compared_row = totals[row["key"]]
        row["comparison"] = compared_row["value"]
        if "opening_trial_difference" in compared_row:
          row["comparison_opening_trial_difference"] = compared_row[
            "opening_trial_difference"
          ]
        if selection is not None:
          row["comparison_draft_difference"] = compared_row["draft_difference"]
      if trace:
        report["comparison_trace"] = other["trace"]
      if other is not report and report["comparison_basis"] != "missing_recorded_activity":
        report["checks"].extend({**item, "scope": "comparison"} for item in other["checks"])
  set_readiness(report)
  return report


def set_readiness(report: Data) -> None:
  scope = report["scope"]
  opening, current = scope["opening"], scope["period"]
  reconciliation_ok = all(item["ok"] for item in report["checks"])
  blockers = []
  if not reconciliation_ok:
    blockers.append("reconciliation_failed")
  if not (opening["posted"] or current["posted"]):
    blockers.append("no_posted_activity")
  if any(counts[state] for counts in (opening, current) for state in ("draft", "held")):
    blockers.append("unresolved_drafts")
  if scope["basis"] == "posted_with_drafts":
    blockers.append("draft_preview")
  if scope.get("opening_trial") is not None or report.get("prior_year") is not None:
    blockers.append("migration_trial")
  report["reconciliation_ok"] = reconciliation_ok
  report["issue_blockers"] = blockers
  report["can_issue"] = not blockers


async def issued_report(graph: Graph, book: int, identity: int) -> Data:
  report = view(await graph.block(identity, "report", book))
  for row in report["rows"]:
    for key, value in row_semantics(report["definition"], row["key"]).items():
      row.setdefault(key, value)
  return report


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
    fail(
      "report",
      "report is not ready for issuing",
      409,
      checks=report["checks"],
      issue_blockers=report["issue_blockers"],
      scope=report["scope"],
    )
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
