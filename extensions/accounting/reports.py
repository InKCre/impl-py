from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from .catalog import get_book, list_accounts
from .domain import exact, fail, period_bounds, signed
from .graph import row_id, Data, Graph, view
from .ledger import Balance, balances, entries, headers, party_totals
from .monthly import SUMMARY, available, cash_legs, flows_current, is_transfer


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
    or any(code.startswith(prefix) for prefix in rule["prefixes"])
    or any(first <= code <= last for first, last in rule["ranges"])
  )


def cash_contributions(lines: list[Data], accounts: dict[int, Data], *, transfer: bool):
  cash_ids = {account for account, value in accounts.items() if value["cash"]}
  for line, value, account, code in cash_legs(lines, cash_ids, transfer=transfer):
    yield (
      code or (accounts[account]["cash_flow"] if account is not None else None),
      line,
      value,
    )


def rules_value(rule: Data, data: Balance, kind: str, parties: dict[int, Fraction]):
  metric = rule["metric"]
  if metric in {"party_debit", "party_credit"}:
    sign = 1 if metric == "party_debit" else -1
    return sum((value for value in parties.values() if value * sign > 0), Fraction())
  if kind == "income-statement":
    if metric == "debit":
      return data.income_debit
    if metric == "credit":
      return data.income_credit
    return data.income_movement
  return getattr(data, metric)


def relevant_accounts(kind: str, accounts: dict[int, Data], summaries: dict[int, Balance]):
  if kind == "balance-sheet":
    return {
      key
      for key, a in accounts.items()
      if a["category"] not in {"income", "expense"} and summaries[key].closing
    }
  if kind == "income-statement":
    return {
      key
      for key, a in accounts.items()
      if a["category"] in {"income", "expense"} and summaries[key].income_movement
    }
  return set()


async def build_report(  # noqa: PLR0913
  graph: Graph,
  book: int,
  definition: Data,
  key: str,
  settings: Data,
  span: tuple[str, str],
  *,
  trace: bool = False,
) -> Data:
  start, end = span
  kind = definition["kind"]
  accounts = {item["id"]: item for item in await list_accounts(graph, book)}
  summary = await balances(graph, book, start, end)
  for identity in accounts:
    summary[identity]
  assets = sum(
    (summary[k].closing for k, a in accounts.items() if a["category"] in {"asset", "cost"}),
    Fraction(),
  )
  liabilities = -sum(
    (summary[k].closing for k, a in accounts.items() if a["category"] == "liability"),
    Fraction(),
  )
  equity = -sum(
    (summary[k].closing for k, a in accounts.items() if a["category"] == "equity"),
    Fraction(),
  )
  unclosed_profit = -sum(
    (
      summary[k].closing
      for k, a in accounts.items()
      if a["category"] in {"income", "expense"}
    ),
    Fraction(),
  )
  profit = -sum(
    (
      summary[k].income_movement
      for k, a in accounts.items()
      if a["category"] in {"income", "expense"}
    ),
    Fraction(),
  )
  equity_change = -sum(
    (
      summary[k].closing - summary[k].opening
      for k, a in accounts.items()
      if a["category"] in {"equity", "income", "expense"}
    ),
    Fraction(),
  )
  other_equity_change = -sum(
    (summary[k].income_movement for k, a in accounts.items() if a["category"] == "equity"),
    Fraction(),
  )
  cash_ids = {k for k, a in accounts.items() if a["cash"]}
  cash_open = sum((summary[k].opening for k in cash_ids), Fraction())
  cash_close = sum((summary[k].closing for k in cash_ids), Fraction())
  party_ids = {
    i
    for i, account in accounts.items()
    if any(
      selected(rule, account) and rule["metric"].startswith("party_")
      for spec in definition["rows"]
      for rule in spec["rules"]
    )
  }
  parties = await party_totals(graph, book, party_ids, end)
  flow_by_code = defaultdict(Fraction)
  unclassified_count = 0
  flow_details: list[tuple[Data, Data, list[int], str | None, Fraction]] = []
  codes = Counter(code for row in definition["rows"] for code in row["cash_flows"])
  if kind == "cash-flow" and cash_ids:
    periods = None if trace else await available(graph, book, start, end)
    if periods is not None:
      periods = [period for period in periods if period["end"] >= start]
      if any(not flows_current(period[SUMMARY], cash_ids) for period in periods):
        periods = None
    if periods is None:
      docs = await headers(graph, book, start=start, end=end)
      async for doc, lines, evidence in entries(
        graph, docs, evidence=trace, dimensions=False
      ):
        for code, line, value in cash_contributions(
          lines, accounts, transfer=is_transfer(doc)
        ):
          if code not in codes:
            code = None
          flow_by_code[code] += value
          unclassified_count += code is None
          if trace:
            flow_details.append((doc, line, evidence, code, value))
    else:
      for period in periods:
        for identity, override, value, count in period[SUMMARY].get("flows", []):
          code = override or (
            accounts[identity]["cash_flow"] if identity is not None else None
          )
          if code not in codes:
            code = None
          flow_by_code[code] += Fraction(value)
          if code is None:
            unclassified_count += count

  known: dict[str, Fraction] = {}
  rows = []
  coverage = defaultdict(Counter)
  builtins = {
    "earnings": unclosed_profit,
    "unclassified": flow_by_code[None],
    "opening_cash": cash_open,
    "closing_cash": cash_close,
  }
  if kind == "trial-balance":
    for identity, account in accounts.items():
      rows.append(
        {
          "key": f"account-{identity}",
          "label": f"{account['code']} {account['name']}",
          "value": exact(summary[identity].closing),
          "accounts": [identity],
          **summary[identity].json(),
        }
      )
  for spec in definition["rows"]:
    value = Fraction()
    used: set[int] = set()
    for rule in spec["rules"]:
      for identity, account in accounts.items():
        if selected(rule, account):
          metric = rule["metric"]
          value += rule["sign"] * rules_value(
            rule, summary[identity], kind, parties[identity]
          )
          used.add(identity)
          if not spec["supplemental"]:
            coverage[identity][metric if metric.startswith("party_") else "normal"] += 1
    for reference, sign in spec["terms"].items():
      value += sign * known[reference]
    if spec["cash_flows"]:
      value += spec["cash_sign"] * sum(flow_by_code[code] for code in spec["cash_flows"])
    if spec["builtin"]:
      value += builtins[spec["builtin"]]
    known[spec["key"]] = value
    rows.append(
      {
        "key": spec["key"],
        "label": spec["label"],
        "value": exact(value),
        "accounts": sorted(used),
      }
    )

  relevant = relevant_accounts(kind, accounts, summary)
  relevant |= {
    identity
    for identity in parties
    if kind == "balance-sheet" and any(parties[identity].values())
  }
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
    code for code, count in codes.items() if count > 1 and flow_by_code[code]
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
        unclassified_count=unclassified_count,
      )
    )
    if not any(row["builtin"] == "unclassified" for row in definition["rows"]):
      rows.append(
        {
          "key": "__unclassified__",
          "label": "未归类现金流",
          "value": exact(flow_by_code[None]),
          "accounts": [],
        }
      )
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
    report["trace"] = await trace_rows(
      graph,
      book,
      definition,
      report,
      accounts,
      parties,
      flow_details,
    )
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


def contribution(  # noqa: PLR0913
  rule: Data,
  kind: str,
  doc: Data,
  line: Data,
  start: str,
  parties: dict,
):
  metric = rule["metric"]
  value = signed(line)
  if kind == "income-statement" and (doc["date"] < start or is_transfer(doc)):
    return Fraction()
  if metric == "opening" and doc["date"] >= start:
    return Fraction()
  if metric in {"debit", "credit"}:
    if line["side"] != metric or doc["date"] < start:
      return Fraction()
    return rule["sign"] * Fraction(line["base_value"])
  if metric in {"party_debit", "party_credit"}:
    balance = parties[line["account_id"]][line["dimensions"].get("party")]
    if balance * (1 if metric == "party_debit" else -1) <= 0:
      return Fraction()
  return rule["sign"] * value


async def trace_rows(  # noqa: PLR0913
  graph: Graph,
  book: int,
  definition: Data,
  report: Data,
  accounts: dict[int, Data],
  parties: dict,
  flows: list,
) -> dict:
  kind = definition["kind"]
  start, end = report["start"], report["end"]
  base_rows = defaultdict(dict)
  prepared = defaultdict(list)
  for spec in definition["rows"]:
    for rule in spec["rules"]:
      for identity, account in accounts.items():
        if selected(rule, account):
          prepared[identity].append((spec["key"], rule))
  cash = {i for i, account in accounts.items() if account["cash"]}
  earnings = {
    i for i, account in accounts.items() if account["category"] in {"income", "expense"}
  }

  def record(key, doc, line, evidence, value):
    if value:
      slot = base_rows[key]
      identity = line["id"]
      if identity in slot:
        slot[identity]["amount"] += value
      else:
        slot[identity] = {
          "transaction_id": doc["id"],
          "posting_id": identity,
          "account_id": line["account_id"],
          "evidence": evidence,
          "amount": value,
        }

  docs = await headers(graph, book, end=end)
  async for doc, lines, evidence in entries(graph, docs, evidence=True):
    for line in lines:
      identity = line["account_id"]
      if kind == "trial-balance":
        record(f"account-{identity}", doc, line, evidence, signed(line))
      for key, rule in prepared[identity]:
        record(
          key, doc, line, evidence, contribution(rule, kind, doc, line, start, parties)
        )
      for spec in definition["rows"]:
        builtin = spec["builtin"]
        if builtin == "earnings" and identity in earnings:
          record(spec["key"], doc, line, evidence, -signed(line))
        if identity in cash and (
          builtin == "closing_cash" or (builtin == "opening_cash" and doc["date"] < start)
        ):
          record(spec["key"], doc, line, evidence, signed(line))
  for doc, line, evidence, code, value in flows:
    if code is None:
      record("__unclassified__", doc, line, evidence, value)
    for spec in definition["rows"]:
      if code in spec["cash_flows"] or (code is None and spec["builtin"] == "unclassified"):
        record(spec["key"], doc, line, evidence, value * spec["cash_sign"])
  for spec in definition["rows"]:
    for reference, sign in spec["terms"].items():
      for entry in base_rows[reference].values():
        doc = {"id": entry["transaction_id"]}
        line = {"id": entry["posting_id"], "account_id": entry["account_id"]}
        record(spec["key"], doc, line, entry["evidence"], sign * entry["amount"])
  return {
    row["key"]: [
      {**item, "amount": exact(item["amount"])}
      for item in base_rows[row["key"]].values()
      if item["amount"]
    ]
    for row in report["rows"]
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
  definition = view(await graph.block(identity, "report_definition", book))
  settings = await get_book(graph, book)
  span = window(settings, period)
  report = await build_report(graph, book, definition, period, settings, span, trace=trace)
  mode = definition.get("comparison")
  if not mode:
    return report
  annual = len(period) == 4
  report["value_label"] = (
    "期末余额" if mode == "fiscal-opening" else "本年累计金额" if annual else "本月金额"
  )
  compared = comparison_window(mode, *span, settings["fiscal_start_month"], annual=annual)
  if compared is None:
    return report
  label, first, last = compared
  other = (
    report
    if (first, last) == span
    else await build_report(
      graph, book, definition, period, settings, (first, last), trace=trace
    )
  )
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
    book,
  )
  await graph.links([(row_id(record), identity, "report_definition")])
  return {"id": row_id(record), **report}
