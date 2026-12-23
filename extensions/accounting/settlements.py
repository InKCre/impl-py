from datetime import UTC, datetime
from fractions import Fraction

from .domain import Action, Settlement, exact, fail, signed
from .graph import row_id, Graph, content, edge, resolver, view


async def active_settlements(graph: Graph, book: int) -> list[dict]:
  result = []
  for row in await graph.children(book, "settlement"):
    payload = view(row)
    if payload["revoked"] is None:
      links = await graph.outgoing((row_id(row),), "settlement_source")
      targets = await graph.outgoing((row_id(row),), "settlement_target")
      result.append({**payload, "source_id": links[0].to_, "target_id": targets[0].to_})
  return result


async def open_posting(graph: Graph, book: int, identity: int) -> tuple[dict, int]:
  block = await graph.block(identity, "posting")
  owners = await graph.uow.blocks.get_incoming_blocks(
    identity,
    edge("posting"),
    resolvers=(resolver("transaction"),),
  )
  if len(owners) != 1:
    fail("posting_id", "posting has no unique voucher", 409, id=identity)
  doc = await graph.block(row_id(owners[0]), "transaction", book)
  data = content(doc)
  if (
    data["state"] != "posted"
    or data["kind"] == "reversal"
    or (
      await graph.uow.blocks.get_incoming_blocks(
        row_id(doc), edge("reverses"), resolvers=(resolver("transaction"),)
      )
    )
  ):
    fail(
      "posting_id", "posting must belong to an effective posted voucher", 409, id=identity
    )
  accounts = await graph.outgoing((identity,), "account")
  parties = await graph.outgoing((identity,), "dimension:party")
  account = await graph.block(accounts[0].to_, "account", book)
  if not content(account)["open_items"] or not parties:
    fail("posting_id", "posting requires an open-item account and a party", id=identity)
  return {**view(block), "account_id": row_id(account), "party_id": parties[0].to_}, row_id(
    doc
  )


async def add_settlement(graph: Graph, book: int, body: Settlement) -> dict:
  if body.source_id == body.target_id:
    fail("target_id", "settlement must connect two different postings")
  amount = Fraction(body.amount)
  if amount <= 0:
    fail("amount", "settlement amount must be positive")
  source, source_tx = await open_posting(graph, book, body.source_id)
  target, target_tx = await open_posting(graph, book, body.target_id)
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
  current = await active_settlements(graph, book)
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
    book,
  )
  await graph.links(
    [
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
