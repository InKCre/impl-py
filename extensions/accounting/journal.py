from collections.abc import Sequence
from datetime import UTC, datetime
from fractions import Fraction

from .catalog import BookContext, list_accounts, load_book
from .domain import (
  Action,
  CashClassification,
  Reverse,
  Reconciliation,
  Transfer,
  Voucher,
  Issues,
  exact,
  fail,
  issue,
  period_bounds,
  period_for,
  reverses_reversal,
  signed,
)
from .graph import (
  Data,
  Graph,
  Node,
  content,
  edge,
  posting_links,
  posting_rows,
  require_node,
  resolver,
  row_id,
  view,
)
from .monthly import (
  SUMMARY,
  Monthly,
  accepts_postings,
  flows_current,
  period_documents,
)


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


async def save_period(graph: Graph, book: int, period: Data) -> Data:
  values = {key: value for key, value in period.items() if key != "id"}
  if "id" in period:
    return await graph.write(await graph.block(period["id"], "period", book), values)
  return view(await graph.add("period", values, book))


def voucher_with_lines(node: Node, lines: list[Data]) -> Data:
  reverses = node.targets("reverses")
  return {
    **view(node.block),
    "currency_id": node.targets("currency")[0],
    "reverses_id": reverses[0] if reverses else None,
    "evidence": sorted(node.targets("evidence")),
    "lines": lines,
  }


async def read_voucher(graph: Graph, node: Node) -> Data:
  tx = row_id(node.block)
  return voucher_with_lines(node, (await graph.postings({tx: node.targets("posting")}))[tx])


async def transaction(graph: Graph, book: int, tx: int) -> Data:
  return await read_voucher(graph, await graph.node(tx, "transaction", book))


def amount_issues(lines: list[Data], commodities: list, currency: object) -> Issues:
  """Check amounts stated by the source, before conversion to the base currency."""
  problems = Issues()
  if len(lines) < 2:
    problems.add("lines", "at least two postings are required")
  for position, (line, commodity) in enumerate(zip(lines, commodities, strict=True), 1):
    if (
      commodity == currency
      and line.get("quantity") is not None
      and Fraction(line["quantity"]) != Fraction(line["value"])
    ):
      problems.add(
        "quantity", "quantity must equal value when the commodities match", line=position
      )
  if total := sum((signed(line, "value") for line in lines), Fraction()):
    problems.add(
      "value",
      "transaction currency debits and credits must balance",
      difference=exact(total),
    )
  return problems


def check_entry(context: BookContext, header: Data, period: str) -> Issues:
  lines = header["lines"]
  currency = header["currency_id"]
  accounts = context.accounts
  problems = amount_issues(
    lines,
    [accounts.get(line["account_id"], {}).get("commodity_id") for line in lines],
    currency,
  )
  if not accepts_postings(context.periods, period):
    problems.add("date", "accounting period is closed", period=period)
  foreign = currency != context.settings["base_currency_id"]
  rate = (
    Fraction(header["exchange_rate"]) if header.get("exchange_rate") is not None else None
  )
  if foreign and (rate is None or rate <= 0):
    problems.add("exchange_rate", "foreign currency requires a positive rate")
  if not foreign and rate not in (None, Fraction(1)):
    problems.add("exchange_rate", "the base currency rate must be one")
  adjustment = header.get("adjustment")
  base_total = Fraction()
  for position, line in enumerate(lines, 1):
    account = accounts.get(line["account_id"])
    if account is None or not account["postable"] or account["inactive"]:
      problems.add(
        "account_id", "account must be active and postable in this book", line=position
      )
    elif (
      account["open_items"]
      and header["kind"] != "reversal"  # Imported history may have no party to repeat.
      and not line["dimensions"].get("party")
    ):
      problems.add("dimensions.party", "this account requires a party", line=position)
    if line.get("quantity") is None:
      problems.add(
        "quantity", "quantity in the account commodity is required", line=position
      )
    if line.get("base_value") is None:
      problems.add("base_value", "base currency amount is required", line=position)
      continue
    base_total += signed(line)
    if not foreign or (rate is not None and rate > 0):
      expected = Fraction(line["value"]) * (rate or 1)
      delta = (
        Fraction(adjustment["amount"])
        if adjustment and adjustment["line"] == position
        else Fraction()
      )
      difference = Fraction(line["base_value"]) - expected
      if difference != delta:
        problems.add(
          "base_value",
          "base amount differs from conversion plus declared adjustment",
          line=position,
          difference=exact(difference),
        )
  if base_total:
    problems.add(
      "base_value",
      "base currency debits and credits must balance",
      difference=exact(base_total),
    )
  if adjustment and (not foreign or adjustment["line"] > len(lines)):
    problems.add("adjustment", "requires a foreign currency and an existing line")
  return problems


def draft_references(body: Voucher) -> set[int]:
  return set(body.evidence).union(*(line.dimensions.values() for line in body.lines))


def prepare_voucher(
  context: BookContext,
  body: Voucher,
  kind: str,
  missing: set[int],
  extra: Data | None,
) -> Data:
  base = context.settings["base_currency_id"]
  currency = body.currency_id or base
  context.commodity(currency)
  accounts = context.accounts
  data = body.model_dump(mode="json")
  lines = data.pop("lines")
  evidence = set(body.evidence)
  issues = Issues(
    issue("evidence", "block does not exist", block_id=id_)
    for id_ in sorted(missing & evidence)
  )
  for position, entry in enumerate(lines, 1):
    account = accounts.get(entry["account_id"])
    if account is None:
      issues.add("account_id", "account does not exist in this book", line=position)
    elif account["commodity_id"] == currency and entry["quantity"] is None:
      entry["quantity"] = entry["value"]
    if entry["base_value"] is None and currency == base:
      entry["base_value"] = entry["value"]
    for role, target in entry["dimensions"].items():
      if target in missing:
        issues.add(
          f"dimensions.{role}", "block does not exist", line=position, block_id=target
        )
  issues.require_valid()
  return {
    **data,
    "state": "draft",
    "number": None,
    "kind": kind,
    **(extra or {}),
    "currency_id": currency,
    "reverses_id": None,
    "evidence": sorted(evidence),
    "lines": lines,
  }


def voucher_header(doc: Data) -> Data:
  return {
    key: value
    for key, value in doc.items()
    if key not in {"id", "currency_id", "reverses_id", "evidence", "lines"}
  }


def voucher_links(doc: Data, tx: int) -> list[tuple[int, int, str]]:
  links = [(tx, doc["currency_id"], "currency")]
  links.extend((tx, identity, "evidence") for identity in doc["evidence"])
  if doc["reverses_id"] is not None:
    links.append((tx, doc["reverses_id"], "reverses"))
  return links


async def write_vouchers(
  graph: Graph,
  book: int,
  docs: Sequence[Data],
  *,
  links: Sequence[tuple[int, int, str]] = (),
  periods: Sequence[Data] = (),
) -> None:
  """Allocate vouchers, postings and new periods together, then connect them in order."""
  forms = [("transaction", voucher_header(doc)) for doc in docs if "id" not in doc]
  forms.extend(("posting", row) for doc in docs for row in posting_rows(doc["lines"]))
  forms.extend(("period", row) for row in periods)
  created = iter(await graph.add_blocks(forms))
  edges = list(dict.fromkeys(links))
  for doc in docs:
    if "id" not in doc:
      doc["id"] = row_id(next(created))
      edges.append((doc["id"], book, "book"))
    edges.extend(voucher_links(doc, doc["id"]))
  header_end = len(edges)
  for doc in docs:
    for position, line in enumerate(doc["lines"], 1):
      line.update(id=row_id(next(created)), position=position)
      edges.extend(posting_links(doc["id"], line["id"], line))
  # Preserve graph order. A reversal opens its month with its header, while
  # batch imports have always linked their new months after the postings.
  position = header_end if docs and docs[0].get("reverses_id") else len(edges)
  edges[position:position] = [(row_id(period), book, "book") for period in created]
  await graph.links(edges)


async def require_unused_reference(
  graph: Graph, book: int, reference: str, tx: int | None
) -> None:
  """Reject a source already entered. Void and reversed vouchers release theirs."""
  rows = await graph.uow.blocks.find_json_field_many(
    (resolver("transaction"),), "reference", (reference,)
  )
  ids = {row_id(row) for row in rows} - {tx}
  if not ids:
    return
  nodes = await graph.nodes(ids, members=[(tuple(ids), "reverses", ("transaction",))])
  reversed_ids = {target for node in nodes.values() for target in node.targets("reverses")}
  for identity in sorted(ids - reversed_ids):
    node = nodes[identity]
    state = content(node.block)["state"]
    if book in node.targets("book") and state != "void":
      fail(
        "reference",
        "a voucher with this reference already exists",
        409,
        transaction_id=identity,
        state=state,
      )


async def draft(  # noqa: PLR0913
  graph: Graph,
  book: int,
  body: Voucher,
  tx: int | None = None,
  *,
  kind: str = "normal",
  extra: Data | None = None,
  context: BookContext | None = None,
) -> Data:
  await graph.require_references(
    book, body.evidence, (line.dimensions for line in body.lines)
  )
  referenced = draft_references(body)
  if context is None:
    ids = referenced | {
      identity for identity in (tx, body.currency_id) if identity is not None
    }
    context = await load_book(graph, book, ids=ids)
  doc = prepare_voucher(context, body, kind, referenced - context.nodes.keys(), extra)
  if body.reference is not None:
    await require_unused_reference(graph, book, body.reference, tx)
  from .bills import EXPECTED, remember_entries, require_unclaimed

  await require_unclaimed(graph, context, {tx or 0: body.evidence}, proposing=True)
  if tx is None:
    await write_vouchers(graph, book, [doc])
    return doc
  node = draft_node(context.nodes, book, tx)
  stored = content(node.block)
  if EXPECTED in stored:
    remember_entries(doc, stored[EXPECTED])
  doc["kind"] = stored["kind"]
  if "reference" not in body.model_fields_set:
    # A client unaware of the field must not release the reference.
    doc["reference"] = stored.get("reference")
  if doc["kind"] == "profit_transfer":
    fail("transaction", "regenerate the profit transfer draft to change its entries", 409)
  await require_unreferenced_draft(graph, node)
  await graph.uow.blocks.delete_many(node.targets("posting"))
  await graph.uow.relations.delete_many(
    {
      row_id(link)
      for link in node.links
      if link.content in {edge("currency"), edge("evidence")}
    }
  )
  await graph.write(node.block, voucher_header(doc))
  doc["id"] = tx
  await write_vouchers(graph, book, [doc])
  return await transaction(graph, book, tx)


def draft_node(nodes: dict[int, Node], book: int, tx: int) -> Node:
  node = require_node(nodes, tx, "transaction", book)
  if content(node.block)["state"] != "draft":
    fail("transaction", "posted and void vouchers are immutable", 409)
  return node


async def require_unreferenced_draft(graph: Graph, node: Node) -> None:
  if not graph.restrict_references:
    return
  # Deleting a draft or replacing postings must not cascade into another book.
  # Lock the targets before checking references to block concurrent FK writers.
  targets = [row_id(node.block), *node.targets("posting")]
  await graph.uow.blocks.get_many(targets, lock=True)
  expected = {row_id(link) for link in node.links if link.content == edge("posting")}
  incoming = await graph.uow.relations.read_incident_edges(
    targets, direction="in", contents=None, disabled_contents=(), limit=len(expected) + 1
  )
  if {link for _, link, *_ in incoming} != expected:
    fail("transaction", "cannot replace or delete a referenced draft", 409)


async def delete_draft(graph: Graph, book: int, tx: int) -> Data:
  node = draft_node(await graph.nodes((tx,)), book, tx)
  await require_unreferenced_draft(graph, node)
  # Deleting the voucher also removes its links, never the evidence itself.
  await graph.uow.blocks.delete_many([tx, *node.targets("posting")])
  return {"id": tx, "deleted": True}


async def check_voucher(graph: Graph, context: BookContext, doc: Data) -> Issues:
  issues = check_entry(context, doc, period_for(doc["date"]))
  if doc["kind"] == "profit_transfer" and not issues:
    expected = await transfer_lines(
      graph, context, doc["transfer_period"], doc["transfer_account"]
    )
    actual = {line["account_id"]: signed(line) for line in doc["lines"]}
    if expected != actual:
      issues.add("lines", "profit transfer draft is stale; regenerate it")
  return issues


async def validate_draft(graph: Graph, book: int, tx: int) -> Data:
  context = await load_book(graph, book, ids=(tx,))
  doc = await read_voucher(graph, draft_node(context.nodes, book, tx))
  problems = await check_voucher(graph, context, doc)
  return {"valid": not problems, "issues": problems, "adjustment": doc.get("adjustment")}


class PostingBatch:
  """One set of voucher numbers and monthly totals per book transaction."""

  def __init__(self, context: BookContext):
    self.context = context
    self.cash = {i for i, account in context.accounts.items() if account["cash"]}
    self.periods: dict[str, Data] = {}
    self.summaries: dict[str, Monthly] = {}
    self.updates: dict[int, Data] = {}

  def record(self, doc: Data, actor: str | None = None) -> None:
    # Imported postings already carry their original state and no local author.
    if doc["state"] == "draft":
      doc.update(state="posted", posted_by=actor)
    key = period_for(doc["date"])
    if key not in self.periods:
      period = self.periods[key] = self.context.periods.get(key) or new_period(key)
      if SUMMARY in period:
        self.summaries[key] = Monthly(period[SUMMARY])
    period = self.periods[key]
    numbers, series = period["sequences"], doc["series"]
    doc["number"] = numbers[series] = numbers.get(series, 0) + 1
    if key in self.summaries:
      self.summaries[key].add(doc, doc["lines"], self.cash)
    if "id" in doc:
      self.updates[doc["id"]] = voucher_header(doc)

  def summarize(self) -> None:
    self.context.periods.update(self.periods)
    for key, summary in self.summaries.items():
      self.periods[key][SUMMARY] = summary.dump()

  async def save(
    self,
    graph: Graph,
    vouchers: Sequence[Data] = (),
    *,
    links: Sequence[tuple[int, int, str]] = (),
  ) -> None:
    self.summarize()
    new = []
    for period in self.periods.values():
      if "id" in period:
        self.updates[period["id"]] = {
          key: value for key, value in period.items() if key != "id"
        }
      else:
        new.append(period)
    await graph.write_many(self.updates)
    await write_vouchers(
      graph, self.context.settings["id"], vouchers, links=links, periods=new
    )


async def post_many(
  graph: Graph, book: int, ids: list[int], actor: str | None
) -> list[Data]:
  if not ids:
    return []
  context = await load_book(graph, book, ids=ids)
  nodes = {identity: draft_node(context.nodes, book, identity) for identity in ids}
  postings = await graph.postings(
    {tx: node.targets("posting") for tx, node in nodes.items()}
  )
  docs = [voucher_with_lines(nodes[identity], postings[identity]) for identity in ids]
  await graph.require_references(
    book,
    (identity for doc in docs for identity in doc["evidence"]),
    (line["dimensions"] for doc in docs for line in doc["lines"]),
  )
  from .bills import require_unclaimed

  await require_unclaimed(graph, context, {doc["id"]: doc["evidence"] for doc in docs})
  batch = PostingBatch(context)
  for doc in docs:
    if doc["kind"] == "profit_transfer" and batch.updates:
      # Closing reads new months from the summaries and legacy months from the graph.
      batch.summarize()
      await graph.write_many(batch.updates)
      batch.updates.clear()
    (await check_voucher(graph, context, doc)).require_valid()
    batch.record(doc, actor)
  await batch.save(graph)
  return docs


async def post(graph: Graph, book: int, tx: int, actor: str | None) -> Data:
  (doc,) = await post_many(graph, book, [tx], actor)
  return doc


async def reverse(graph: Graph, book: int, body: Reverse, tx: int) -> Data:
  from .settlements import settlement_views

  context = await load_book(
    graph,
    book,
    ids=(tx,),
    members=[((tx,), "reverses", ("transaction",)), ((book,), "book", ("settlement",))],
  )
  node = require_node(context.nodes, tx, "transaction", book)
  original = await read_voucher(graph, node)
  if original["state"] != "posted":
    fail("transaction", "only posted vouchers can be reversed", 409)
  if original["kind"] == "reversal":
    fail("transaction", "a reversal cannot be reversed; enter a new voucher instead", 409)
  for identity, candidate in context.nodes.items():
    if candidate.block.resolver == resolver("transaction") and tx in candidate.targets(
      "reverses"
    ):
      fail("transaction", "voucher already has a reversal", 409, reversal_id=identity)
  posting_ids = {line["id"] for line in original["lines"]}
  if any(
    {row["source_id"], row["target_id"]} & posting_ids
    for row in settlement_views(context.nodes, book)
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
  await graph.require_references(
    book, command.evidence, (line.dimensions for line in command.lines)
  )
  # Evidence and dimension targets came from existing foreign-key-backed edges.
  doc = prepare_voucher(
    context, command, "reversal", set(), {"original_kind": original["kind"]}
  )
  doc["reverses_id"] = tx
  (await check_voucher(graph, context, doc)).require_valid()
  batch = PostingBatch(context)
  batch.record(doc, body.actor)
  await batch.save(graph, [doc])
  return doc


async def reconcile(
  graph: Graph, book: int, record: Reconciliation, tx: int, posting: int
) -> Data:
  doc = await transaction(graph, book, tx)
  if doc["state"] != "posted":
    fail("transaction", "only posted vouchers can be reconciled", 409)
  if posting not in {line["id"] for line in doc["lines"]}:
    fail("posting", "not found in this voucher", 404, id=posting)
  if record.evidence_id is not None and not await graph.uow.blocks.existing_ids(
    (record.evidence_id,)
  ):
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
  graph: Graph, book: int, record: CashClassification, tx: int, posting: int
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
  current = await graph.uow.relations.get_outgoing_many(
    (tx,), to_ids=(target,), content=edge("evidence")
  )
  if add and not current:
    if target == tx or target not in await graph.uow.blocks.existing_ids((target,)):
      fail("block_id", "evidence must be a different existing block", 404)
    await graph.links([(tx, target, "evidence")])
  if not add:
    await graph.uow.relations.delete_many({row_id(link) for link in current})
  return {"block_id": target, "attached": add}


async def transfer_lines(
  graph: Graph, context: BookContext, key: str, offset: int
) -> dict[int, Fraction]:
  from .ledger import balances

  _, end = period_bounds(key)
  movements = await balances(
    graph, context.settings["id"], None, end.isoformat(), periods=context.periods
  )
  amounts: dict[int, Fraction] = {}
  for account in context.accounts.values():
    identity = account["id"]
    if account["category"] in {"income", "expense"}:
      value = movements[identity].closing
      if value:
        amounts[identity] = -value
  total = sum(amounts.values(), Fraction())
  if total:
    amounts[offset] = -total
  return amounts


async def profit_transfer(
  graph: Graph, book: int, body: Transfer, key: str, *, reject_pending: bool = False
) -> Data:
  _, last = period_bounds(key)
  context = await load_book(graph, book, ids=(body.account_id,))
  account = content(require_node(context.nodes, body.account_id, "account", book).block)
  if account["category"] != "equity" or not account["postable"] or account["inactive"]:
    fail("account_id", "profit transfer requires an active postable equity account")
  if not accepts_postings(context.periods, key):
    fail("period", "period is closed", 409)
  if reject_pending:
    pending = await graph.uow.blocks.incoming_json_fields(
      book,
      edge("book"),
      resolver("transaction"),
      filters=(
        ("state", "eq", "draft"),
        ("date", "eq", last.isoformat()),
        ("kind", "eq", "profit_transfer"),
      ),
    )
    if pending:
      fail(
        "period",
        "review the existing profit transfer draft before regenerating",
        409,
        transaction_id=pending[0]["id"],
      )
  amounts = await transfer_lines(graph, context, key, body.account_id)
  if not amounts:
    return {"period": key, "lines": []}
  base = context.settings["base_currency_id"]
  accounts = context.accounts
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
    context=context,
  )


async def change_period(
  graph: Graph, book: int, action: Action, key: str, *, close: bool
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
    issues = Issues()
    for row in await list_accounts(graph, book):
      amount = closing[row["id"]].closing
      if amount and row["category"] in {"income", "expense"}:
        issues.add(
          "period",
          "profit transfer is pending",
          account_id=row["id"],
          balance=exact(amount),
        )
    if sum(item.closing for item in closing.values()):
      issues.add("period", "trial balance differs from zero")
    drafts = await graph.uow.blocks.incoming_json_fields(
      book,
      edge("book"),
      resolver("transaction"),
      filters=(("state", "eq", "draft"), ("date", "lte", end.isoformat())),
    )
    if drafts:
      issues.add(
        "transactions", "period still has draft vouchers", ids=[d["id"] for d in drafts]
      )
    issues.require_valid()
  period["closed"] = close
  period["history"].append(
    {
      "action": "close" if close else "reopen",
      "actor": action.actor,
      "reason": action.reason,
      "at": datetime.now(UTC).isoformat(),
    }
  )
  periods[key] = await save_period(graph, book, period)
  return period_view(periods, key)


def period_view(periods: dict[str, Data], key: str) -> Data:
  period = periods.get(key) or new_period(key)
  return {
    **{field: value for field, value in period.items() if field != SUMMARY},
    "accepts_postings": accepts_postings(periods, key),
  }


async def period_status(graph: Graph, book: int, period: str) -> Data:
  period_bounds(period)
  periods = await period_documents(graph, book)
  return period_view(periods, period)


async def repair_reversal(graph: Graph, doc: Data) -> None:
  """Give an old chained reversal the meaning its amounts have.

  An even chain restores the source voucher, so it becomes a voucher in its own right.
  An odd chain cancels it, so it only needs to state the source's purpose.
  """
  links = []
  tx = doc["id"]
  while found := await graph.outgoing((tx,), "reverses"):
    links.append(found[0])
    tx = found[0].to_block_id
  source = content(await graph.block(tx, "transaction"))
  if len(links) % 2:
    doc["original_kind"] = source.get("original_kind", source["kind"])
  else:
    del doc["original_kind"]
    doc.update(kind=source["kind"], reinstates=links[0].to_block_id)
    await graph.uow.relations.delete_many({row_id(links[0])})
  await graph.write(await graph.block(doc["id"], "transaction"), voucher_header(doc))


async def rebuild_summary(graph: Graph, book: int, key: str) -> Data:
  from .ledger import entries, headers

  period_bounds(key)
  period = (await period_documents(graph, book)).get(key) or new_period(key)
  cash = {account["id"] for account in await list_accounts(graph, book) if account["cash"]}
  summary = Monthly({})
  docs = await headers(graph, book, start=period["start"], end=period["end"])
  for doc in filter(reverses_reversal, docs):
    await repair_reversal(graph, doc)
  async for doc, lines, _ in entries(graph, docs, dimensions=False):
    summary.add(doc, lines, cash)
  period[SUMMARY] = summary.dump()
  await save_period(graph, book, period)
  return {"period": key, "transactions": len(docs), "accounts": len(summary.accounts)}
