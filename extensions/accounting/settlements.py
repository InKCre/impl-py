from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from fractions import Fraction

from .domain import Action, Settlement, exact, fail, is_effective, reverses_reversal, signed
from .graph import Data, Graph, Node, batches, content, require_node, resolver, row_id, view


def settlement_views(nodes: dict[int, Node], book: int) -> list[dict]:
  result = []
  for node in nodes.values():
    if node.block.resolver != resolver("settlement") or book not in node.targets("book"):
      continue
    payload = view(node.block)
    if payload["revoked"] is None:
      result.append(
        {
          **payload,
          "source_id": node.targets("settlement_source")[0],
          "target_id": node.targets("settlement_target")[0],
        }
      )
  return result


async def active_settlements(graph: Graph, book: int) -> list[dict]:
  return settlement_views(
    await graph.nodes((), members=[((book,), "book", ("settlement",))]), book
  )


def applied_amounts(settlements: Iterable[Data]) -> dict[int, Fraction]:
  amounts: dict[int, Fraction] = defaultdict(Fraction)
  for item in settlements:
    amount = Fraction(item["amount"])
    amounts[item["source_id"]] += amount
    amounts[item["target_id"]] += amount
  return amounts


async def pending_items(graph: Graph, book: int, *, offset: int, limit: int) -> Data:
  from .catalog import list_accounts
  from .ledger import entries, headers

  accounts = {
    account["id"] for account in await list_accounts(graph, book) if account["open_items"]
  }
  if not accounts:
    return {"rows": [], "next_offset": None}
  docs = await headers(graph, book)
  if chained := [doc["id"] for doc in docs if reverses_reversal(doc)]:
    fail(
      "transactions",
      "rebuild the monthly summaries of these chained reversals first",
      409,
      ids=chained,
    )
  reversal_ids = [doc["id"] for doc in docs if doc["kind"] == "reversal"]
  reversed_ids = {
    link.to_
    for batch in batches(reversal_ids)
    for link in await graph.outgoing(batch, "reverses")
  }
  effective = [
    doc for doc in docs if is_effective(doc, reversed_=doc["id"] in reversed_ids)
  ]
  applied = applied_amounts(await active_settlements(graph, book))
  rows: list[Data] = []
  matched = 0
  async for doc, postings, _ in entries(graph, effective, dimensions=True):
    for posting in postings:
      if posting["account_id"] not in accounts or not (
        party := posting["dimensions"].get("party")
      ):
        continue
      balance = signed(posting)
      remaining = abs(balance) - applied.get(posting["id"], Fraction())
      if remaining <= 0:
        continue
      if matched >= offset:
        if len(rows) == limit:
          return {"rows": rows, "next_offset": offset + limit}
        rows.append(
          {
            "id": posting["id"],
            "transaction_id": doc["id"],
            "date": doc["date"],
            "account_id": posting["account_id"],
            "party_id": party,
            "side": "debit" if balance > 0 else "credit",
            "remaining": exact(remaining),
          }
        )
      matched += 1
  return {"rows": rows, "next_offset": None}


async def settlement_postings(
  graph: Graph, book: int, nodes: dict[int, Node], identities: tuple[int, int]
) -> list[tuple[dict, int]]:
  context = await graph.nodes(
    (
      target
      for identity in identities
      if identity in nodes
      for target in nodes[identity].targets("account")
    ),
    members=[(identities, "posting", ("transaction",))],
  )
  owners: dict[int, list[Node]] = {identity: [] for identity in identities}
  for node in context.values():
    if node.block.resolver == resolver("transaction"):
      for identity in node.targets("posting"):
        if identity in owners:
          owners[identity].append(node)
  tx_ids = [row_id(node.block) for matches in owners.values() for node in matches]
  reversals = await graph.nodes((), members=[(tx_ids, "reverses", ("transaction",))])
  reversed_ids = {
    target for node in reversals.values() for target in node.targets("reverses")
  }
  result = []
  for identity in identities:
    posting = require_node(nodes, identity, "posting")
    matches = owners[identity]
    if len(matches) != 1:
      fail("posting_id", "posting has no unique voucher", 409, id=identity)
    tx = row_id(matches[0].block)
    doc = content(require_node(context, tx, "transaction", book).block)
    if not is_effective(doc, reversed_=tx in reversed_ids):
      fail(
        "posting_id", "posting must belong to an effective posted voucher", 409, id=identity
      )
    account = require_node(context, posting.targets("account")[0], "account", book)
    parties = posting.targets("dimension:party")
    if not content(account.block)["open_items"] or not parties:
      fail("posting_id", "posting requires an open-item account and a party", id=identity)
    result.append(
      (
        {
          **view(posting.block),
          "account_id": row_id(account.block),
          "party_id": parties[0],
        },
        tx,
      )
    )
  return result


async def add_settlement(graph: Graph, book: int, body: Settlement) -> dict:
  if body.source_id == body.target_id:
    fail("target_id", "settlement must connect two different postings")
  amount = Fraction(body.amount)
  if amount <= 0:
    fail("amount", "settlement amount must be positive")
  ids = (body.source_id, body.target_id)
  nodes = await graph.nodes(ids, members=[((book,), "book", ("settlement",))])
  (source, source_tx), (target, target_tx) = await settlement_postings(
    graph, book, nodes, ids
  )
  await graph.require_references(
    book, (), ({"party": line["party_id"]} for line in (source, target))
  )
  if (
    source_tx == target_tx
    or source["account_id"] != target["account_id"]
    or source["party_id"] != target["party_id"]
  ):
    fail(
      "target_id",
      "settlement requires different vouchers, the same account and the same party",
    )
  if signed(source) * signed(target) >= 0:
    fail("target_id", "settlement postings must have opposing balances")
  applied = applied_amounts(settlement_views(nodes, book))
  for line in (source, target):
    remaining = abs(signed(line)) - applied.get(line["id"], Fraction())
    if amount > remaining:
      fail(
        "amount",
        "settlement exceeds the open balance",
        posting_id=line["id"],
        remaining=exact(remaining),
      )
  created = await graph.add(
    "settlement",
    {
      "amount": exact(amount),
      "actor": body.actor,
      "at": datetime.now(UTC).isoformat(),
      "revoked": None,
    },
  )
  await graph.links(
    [
      (row_id(created), book, "book"),
      (row_id(created), body.source_id, "settlement_source"),
      (row_id(created), body.target_id, "settlement_target"),
      (body.source_id, body.target_id, f"settles:{row_id(created)}"),
    ]
  )
  return {**view(created), "source_id": body.source_id, "target_id": body.target_id}


async def revoke(graph: Graph, book: int, identity: int, body: Action) -> dict:
  row = await graph.block(identity, "settlement", book)
  data = content(row)
  if data["revoked"] is not None:
    fail("settlement", "settlement already revoked", 409)
  sources = await graph.outgoing((identity,), "settlement_source")
  links = await graph.outgoing((sources[0].to_,), f"settles:{identity}")
  await graph.uow.relations.delete_many({row_id(link) for link in links})
  return await graph.write(
    row,
    {
      **data,
      "revoked": {
        **body.model_dump(),
        "at": datetime.now(UTC).isoformat(),
      },
    },
  )
