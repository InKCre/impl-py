from datetime import UTC, datetime
from fractions import Fraction

from .catalog import get_book, list_accounts
from .domain import (
  Action,
  CashClassification,
  Reverse,
  Reconciliation,
  Transfer,
  Voucher,
  Problem,
  exact,
  fail,
  issue,
  period_bounds,
  period_for,
  signed,
)
from .graph import row_id, Data, Graph, content, edge, view


from .monthly import SUMMARY, Monthly, closed_through, flows_current, period_documents


def new_period(key: str) -> Data:
  start, end = period_bounds(key)
  return {
    "key": key,
    "start": start.isoformat(),
    "end": end.isoformat(),
    "closed": False,
    "sequences": {},
    "history": [],
    SUMMARY: Monthly({}).dump(),
  }


def assign_number(period: Data, series: str) -> int:
  sequences = period["sequences"]
  sequences[series] = sequences.get(series, 0) + 1
  return sequences[series]


async def save_period(graph: Graph, book: int, period: Data) -> Data:
  values = {key: value for key, value in period.items() if key != "id"}
  if "id" in period:
    return await graph.write(await graph.block(period["id"], "period", book), values)
  return view(await graph.add("period", values, book))


async def transaction(graph: Graph, book: int, tx: int) -> Data:
  row = await graph.block(tx, "transaction", book)
  currency = (await graph.outgoing((tx,), "currency"))[0].to_
  reverses = await graph.outgoing((tx,), "reverses")
  return {
    **view(row),
    "currency_id": currency,
    "reverses_id": reverses[0].to_ if reverses else None,
    "evidence": sorted(link.to_ for link in await graph.outgoing((tx,), "evidence")),
    "lines": (await graph.postings((tx,)))[tx],
  }


def check_entry(  # noqa: PLR0913
  header: Data,
  lines: list[Data],
  accounts: dict[int, Data],
  base_currency: int,
  currency: int,
  period: Data,
) -> list[Data]:
  problems = []
  if len(lines) < 2:
    problems.append(issue("lines", "at least two postings are required"))
  if period["closed"]:
    problems.append(issue("date", "accounting period is closed", period=period["key"]))
  foreign = currency != base_currency
  rate = (
    Fraction(header["exchange_rate"]) if header.get("exchange_rate") is not None else None
  )
  if foreign and (rate is None or rate <= 0):
    problems.append(issue("exchange_rate", "foreign currency requires a positive rate"))
  if not foreign and rate not in (None, Fraction(1)):
    problems.append(issue("exchange_rate", "the base currency rate must be one"))
  value_total = base_total = Fraction()
  for position, line in enumerate(lines, 1):
    account = accounts.get(line["account_id"])
    if account is None or not account["postable"] or account["inactive"]:
      problems.append(
        issue(
          "account_id", "account must be active and postable in this book", line=position
        )
      )
    elif account["open_items"] and not line["dimensions"].get("party"):
      problems.append(
        issue("dimensions.party", "this account requires a party", line=position)
      )
    if line.get("quantity") is None:
      problems.append(
        issue("quantity", "quantity in the account commodity is required", line=position)
      )
    if (
      account is not None
      and account["commodity_id"] == currency
      and line.get("quantity") is not None
      and Fraction(line["quantity"]) != Fraction(line["value"])
    ):
      problems.append(
        issue(
          "quantity", "quantity must equal value when the commodities match", line=position
        )
      )
    value_total += signed(line, "value")
    if line.get("base_value") is None:
      problems.append(
        issue("base_value", "base currency amount is required", line=position)
      )
      continue
    base_total += signed(line)
    if not foreign or (rate is not None and rate > 0):
      expected = Fraction(line["value"]) * (rate or 1)
      adjustment = header.get("adjustment")
      delta = (
        Fraction(adjustment["amount"])
        if adjustment and adjustment["line"] == position
        else Fraction()
      )
      if Fraction(line["base_value"]) != expected + delta:
        problems.append(
          issue(
            "base_value",
            "base amount differs from conversion plus declared adjustment",
            line=position,
            difference=exact(Fraction(line["base_value"]) - expected),
          )
        )
  if value_total:
    problems.append(
      issue(
        "value",
        "transaction currency debits and credits must balance",
        difference=exact(value_total),
      )
    )
  if base_total:
    problems.append(
      issue(
        "base_value",
        "base currency debits and credits must balance",
        difference=exact(base_total),
      )
    )
  if header.get("adjustment") and (
    not foreign or header["adjustment"]["line"] > len(lines)
  ):
    problems.append(issue("adjustment", "requires a foreign currency and an existing line"))
  return problems


async def draft(  # noqa: PLR0913
  graph: Graph,
  book: int,
  body: Voucher,
  tx: int | None = None,
  *,
  kind: str = "normal",
  extra: Data | None = None,
) -> Data:
  settings = await get_book(graph, book)
  base = settings["base_currency_id"]
  currency = body.currency_id or base
  await graph.block(currency, "commodity", book)
  accounts = {row["id"]: row for row in await list_accounts(graph, book)}
  lines = [line.model_dump(mode="json") for line in body.lines]
  referenced = set(body.evidence)
  for entry in lines:
    referenced.update(entry["dimensions"].values())
    account = accounts.get(entry["account_id"])
    if account and account["commodity_id"] == currency and entry["quantity"] is None:
      entry["quantity"] = entry["value"]
    if entry["base_value"] is None and currency == base:
      entry["base_value"] = entry["value"]
  missing = referenced - await graph.known_ids(referenced)
  issues = [
    issue("evidence", "block does not exist", block_id=id_)
    for id_ in sorted(missing & set(body.evidence))
  ]
  for position, entry in enumerate(lines, 1):
    if entry["account_id"] not in accounts:
      issues.append(
        issue("account_id", "account does not exist in this book", line=position)
      )
    for role, target in entry["dimensions"].items():
      if target in missing:
        issues.append(
          issue(
            f"dimensions.{role}", "block does not exist", line=position, block_id=target
          )
        )
  if issues:
    raise Problem(422, *issues)
  header = {
    **body.model_dump(mode="json", exclude={"lines", "evidence", "currency_id"}),
    "state": "draft",
    "number": None,
    "kind": kind,
    **(extra or {}),
  }
  if tx is None:
    row = await graph.add("transaction", header, book)
    tx = row_id(row)
  else:
    row = await require_draft(graph, book, tx)
    before = content(row)
    header["kind"] = before["kind"]
    if before["kind"] == "profit_transfer":
      fail("transaction", "regenerate the profit transfer draft to change its entries", 409)
    await remove_draft_parts(graph, tx)
    await graph.write(row, header)
  await graph.links(
    [
      (tx, currency, "currency"),
      *[(tx, item, "evidence") for item in sorted(set(body.evidence))],
    ]
  )
  await graph.append_postings([(tx, lines)])
  return await transaction(graph, book, tx)


async def require_draft(graph: Graph, book: int, tx: int):
  row = await graph.block(tx, "transaction", book)
  if content(row)["state"] != "draft":
    fail("transaction", "posted and void vouchers are immutable", 409)
  return row


async def remove_draft_parts(graph: Graph, tx: int) -> None:
  for line in await graph.outgoing((tx,), "posting"):
    await graph.uow.blocks.delete(line.to_)
  links = [
    *await graph.outgoing((tx,), "currency"),
    *await graph.outgoing((tx,), "evidence"),
  ]
  await graph.uow.relations.delete_many({row_id(link) for link in links})


async def delete_draft(graph: Graph, book: int, tx: int) -> Data:
  await require_draft(graph, book, tx)
  await remove_draft_parts(graph, tx)
  await graph.uow.blocks.delete(tx)
  return {"id": tx, "deleted": True}


async def validate_draft(graph: Graph, book: int, tx: int) -> tuple[Data, Data, list[Data]]:
  await require_draft(graph, book, tx)
  doc = await transaction(graph, book, tx)
  accounts = {row["id"]: row for row in await list_accounts(graph, book)}
  key = period_for(doc["date"])
  periods = await period_documents(graph, book)
  period = periods.get(key) or new_period(key)
  settings = await get_book(graph, book)
  issues = check_entry(
    doc,
    doc["lines"],
    accounts,
    settings["base_currency_id"],
    doc["currency_id"],
    {**period, "closed": key <= closed_through(periods)},
  )
  if doc["kind"] == "profit_transfer" and not issues:
    expected = await transfer_lines(
      graph, book, doc["transfer_period"], doc["transfer_account"]
    )
    actual = {line["account_id"]: signed(line) for line in doc["lines"]}
    if expected != actual:
      issues.append(issue("lines", "profit transfer draft is stale; regenerate it"))
  return doc, period, issues


async def post(graph: Graph, book: int, tx: int, actor: str | None) -> Data:
  row = await require_draft(graph, book, tx)
  doc, period, issues = await validate_draft(graph, book, tx)
  if issues:
    raise Problem(422, *issues)
  await graph.write(
    row,
    {
      **content(row),
      "state": "posted",
      "number": assign_number(period, doc["series"]),
      "posted_by": actor,
    },
  )
  if SUMMARY in period:
    summary = Monthly(period[SUMMARY])
    cash = {
      account["id"] for account in await list_accounts(graph, book) if account["cash"]
    }
    summary.add(doc, doc["lines"], cash)
    period[SUMMARY] = summary.dump()
  await save_period(graph, book, period)
  return await transaction(graph, book, tx)


async def reverse(graph: Graph, book: int, tx: int, body: Reverse) -> Data:
  from .settlements import active_settlements

  original = await transaction(graph, book, tx)
  if original["state"] != "posted":
    fail("transaction", "only posted vouchers can be reversed", 409)
  reversals = await graph.uow.blocks.get_incoming_blocks(
    tx,
    "extensions.accounting.reverses",
    resolvers=("extensions.accounting.transaction.v1",),
  )
  if reversals:
    fail(
      "transaction", "voucher already has a reversal", 409, reversal_id=row_id(reversals[0])
    )
  posting_ids = {line["id"] for line in original["lines"]}
  if any(
    {row["source_id"], row["target_id"]} & posting_ids
    for row in await active_settlements(graph, book)
  ):
    fail("transaction", "revoke active settlements before reversing the voucher", 409)
  fields = ("account_id", "side", "memo", "dimensions", "cash_flow")
  lines = [
    {
      **{key: line.get(key) for key in fields},
      **{key: exact(-Fraction(line[key])) for key in ("value", "quantity", "base_value")},
    }
    for line in original["lines"]
  ]
  adjustment = original.get("adjustment")
  if adjustment:
    adjustment = {**adjustment, "amount": exact(-Fraction(adjustment["amount"]))}
  command = Voucher.model_validate(
    {
      "date": body.date,
      "memo": body.reason,
      "series": body.series or original["series"],
      "currency_id": original["currency_id"],
      "exchange_rate": original.get("exchange_rate"),
      "adjustment": adjustment,
      "created_by": body.actor,
      "evidence": original["evidence"],
      "lines": lines,
    }
  )
  doc = await draft(
    graph, book, command, kind="reversal", extra={"original_kind": original["kind"]}
  )
  await graph.links([(doc["id"], tx, "reverses")])
  return await post(graph, book, doc["id"], body.actor)


async def reconcile(
  graph: Graph, book: int, tx: int, posting: int, record: Reconciliation
) -> Data:
  doc = await transaction(graph, book, tx)
  if doc["state"] != "posted":
    fail("transaction", "only posted vouchers can be reconciled", 409)
  if posting not in {line["id"] for line in doc["lines"]}:
    fail("posting", "not found in this voucher", 404, id=posting)
  if record.evidence_id is not None and not await graph.known_ids((record.evidence_id,)):
    fail("evidence_id", "not found", 404)
  row = await graph.block(posting, "posting")
  data = content(row)
  history = data.get("reconciliation_history", [])
  when = record.date.isoformat()
  history.append({**record.model_dump(mode="json"), "at": datetime.now(UTC).isoformat()})
  if record.evidence_id is not None and not await graph.uow.relations.get_outgoing_many(
    (posting,), to_ids=(record.evidence_id,), content=edge("reconciliation_evidence")
  ):
    await graph.links([(posting, record.evidence_id, "reconciliation_evidence")])
  await graph.write(
    row,
    {
      **data,
      "reconcile_state": record.state,
      "reconcile_date": when,
      "reconciliation_history": history,
    },
  )
  return {"posting_id": posting, "state": record.state, "date": when, "history": history}


async def classify_cash(
  graph: Graph, book: int, tx: int, posting: int, record: CashClassification
) -> Data:
  doc = await transaction(graph, book, tx)
  if doc["state"] != "posted":
    fail("transaction", "only posted vouchers can be reclassified", 409)
  line = next((line for line in doc["lines"] if line["id"] == posting), None)
  if line is None:
    fail("posting", "not found in this voucher", 404, id=posting)
  previous = line.get("cash_flow")
  history = line.get("cash_flow_history", [])
  if previous != record.cash_flow:
    row = await graph.block(posting, "posting")
    history = [
      *history,
      {
        **record.model_dump(),
        "previous": previous,
        "at": datetime.now(UTC).isoformat(),
      },
    ]
    await graph.write(
      row, {**content(row), "cash_flow": record.cash_flow, "cash_flow_history": history}
    )
    period = (await period_documents(graph, book))[period_for(doc["date"])]
    cash = {
      account["id"] for account in await list_accounts(graph, book) if account["cash"]
    }
    if SUMMARY in period and flows_current(period[SUMMARY], cash):
      summary = Monthly(period[SUMMARY])
      summary.adjust_flows(doc, doc["lines"], cash, -1)
      line["cash_flow"] = record.cash_flow
      summary.adjust_flows(doc, doc["lines"], cash, 1)
      period[SUMMARY] = summary.dump()
      await save_period(graph, book, period)
  return {"posting_id": posting, "cash_flow": record.cash_flow, "history": history}


async def attach_evidence(
  graph: Graph, book: int, tx: int, target: int, *, add: bool
) -> Data:
  await graph.block(tx, "transaction", book)
  current = [link for link in await graph.outgoing((tx,), "evidence") if link.to_ == target]
  if add and not current:
    if target == tx or target not in await graph.known_ids((target,)):
      fail("block_id", "evidence must be a different existing block", 404)
    await graph.links([(tx, target, "evidence")])
  if not add:
    await graph.uow.relations.delete_many({row_id(link) for link in current})
  return {"block_id": target, "attached": add}


async def transfer_lines(
  graph: Graph, book: int, key: str, offset: int
) -> dict[int, Fraction]:
  from .ledger import balances

  _, end = period_bounds(key)
  account_rows = await list_accounts(graph, book)
  movements = await balances(graph, book, None, end.isoformat())
  amounts: dict[int, Fraction] = {}
  for account in account_rows:
    identity = account["id"]
    if account["category"] in {"income", "expense"}:
      value = movements[identity].closing
      if value:
        amounts[identity] = -value
  total = sum(amounts.values(), Fraction())
  if total:
    amounts[offset] = -total
  return amounts


async def profit_transfer(graph: Graph, book: int, key: str, body: Transfer) -> Data:
  _, last = period_bounds(key)
  account = content(await graph.block(body.account_id, "account", book))
  if account["category"] != "equity" or not account["postable"] or account["inactive"]:
    fail("account_id", "profit transfer requires an active postable equity account")
  if key <= closed_through(await period_documents(graph, book)):
    fail("period", "period is closed", 409)
  amounts = await transfer_lines(graph, book, key, body.account_id)
  if not amounts:
    return {"period": key, "lines": []}
  base = (await get_book(graph, book))["base_currency_id"]
  accounts = {row["id"]: row for row in await list_accounts(graph, book)}
  lines = []
  for key_id, amount in amounts.items():
    if accounts[key_id]["commodity_id"] != base:
      fail(
        "account_id",
        "transfer requires an explicit quantity for accounts in a different commodity",
        account_id=key_id,
      )
    lines.append(
      {
        "account_id": key_id,
        "side": "debit" if amount > 0 else "credit",
        "value": exact(abs(amount)),
      }
    )
  return await draft(
    graph,
    book,
    Voucher.model_validate(
      {
        "date": last,
        "memo": "结转损益",
        "series": body.series,
        "created_by": body.actor,
        "lines": lines,
      }
    ),
    kind="profit_transfer",
    extra={"transfer_period": key, "transfer_account": body.account_id},
  )


async def change_period(
  graph: Graph, book: int, key: str, action: Action, *, close: bool
) -> Data:
  from .ledger import balances

  _, end = period_bounds(key)
  periods = await period_documents(graph, book)
  period = periods.get(key) or new_period(key)
  if period["closed"] == close:
    fail("period", "period already in the requested state", 409)
  if any(item > key and data["closed"] for item, data in periods.items()):
    fail("period", "reopen later closed periods first", 409)
  if close:
    closing = await balances(graph, book, None, end.isoformat())
    issues = []
    for row in await list_accounts(graph, book):
      amount = closing[row["id"]].closing
      if amount and row["category"] in {"income", "expense"}:
        issues.append(
          issue(
            "period",
            "profit transfer is pending",
            account_id=row["id"],
            balance=exact(amount),
          )
        )
    if sum(item.closing for item in closing.values()):
      issues.append(issue("period", "trial balance differs from zero"))
    drafts = [
      row_id(row)
      for row in await graph.children(book, "transaction")
      if (data := content(row))["state"] == "draft" and period_for(data["date"]) <= key
    ]
    if drafts:
      issues.append(issue("transactions", "period still has draft vouchers", ids=drafts))
    if issues:
      raise Problem(422, *issues)
  period["closed"] = close
  period["history"].append(
    {
      "action": "close" if close else "reopen",
      "actor": action.actor,
      "reason": action.reason,
      "at": datetime.now(UTC).isoformat(),
    }
  )
  return period_view(await save_period(graph, book, period))


def period_view(period: Data) -> Data:
  return {key: value for key, value in period.items() if key != SUMMARY}


async def rebuild_summary(graph: Graph, book: int, key: str) -> Data:
  from .ledger import entries, headers

  period_bounds(key)
  period = (await period_documents(graph, book)).get(key) or new_period(key)
  cash = {account["id"] for account in await list_accounts(graph, book) if account["cash"]}
  summary = Monthly({})
  docs = await headers(graph, book, start=period["start"], end=period["end"])
  async for doc, lines, _ in entries(graph, docs, dimensions=False):
    summary.add(doc, lines, cash)
  period[SUMMARY] = summary.dump()
  await save_period(graph, book, period)
  return {"period": key, "transactions": len(docs), "accounts": len(summary.accounts)}
