from datetime import UTC, datetime
from fractions import Fraction

from .domain import Action, Settlement, exact, fail, signed
from .graph import Graph, Node, content, require_node, resolver, row_id, view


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
    if doc["state"] != "posted" or doc["kind"] == "reversal" or tx in reversed_ids:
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
  current = settlement_views(nodes, book)
  for line in (source, target):
    used = sum(
      Fraction(item["amount"])
      for item in current
      if line["id"] in (item["source_id"], item["target_id"])
    )
    remaining = abs(signed(line)) - used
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
