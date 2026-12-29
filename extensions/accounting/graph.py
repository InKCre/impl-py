"""Accounting types and graph access inside the caller's unit of work."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
import json
from typing import Any

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel

from .domain import fail

PREFIX = "extensions.accounting."
TYPES = (
  "book",
  "account",
  "commodity",
  "transaction",
  "posting",
  "period",
  "report_definition",
  "report",
  "party",
  "settlement",
  "import",
  "source_file",
  "bill_row",
  "bill_import",
  "request",
)
BATCH = 2000
type Data = dict[str, Any]


def resolver(kind: str) -> str:
  return f"{PREFIX}{kind}.v1"


def edge(label: str) -> str:
  return PREFIX + label


def content(block: BlockModel) -> Data:
  return json.loads(block.content)


def row_id(row: BlockModel | RelationModel) -> int:
  assert row.id is not None
  return row.id


def view(block: BlockModel) -> Data:
  return {"id": row_id(block), **content(block)}


def encoded(data: Data) -> str:
  return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def batches[T](values: Sequence[T]):
  for start in range(0, len(values), BATCH):
    yield values[start : start + BATCH]


@dataclass
class Node:
  block: BlockModel
  links: list[RelationModel] = field(default_factory=list)

  def targets(self, label: str) -> list[int]:
    return [link.to_ for link in self.links if link.content == edge(label)]

  def posting(self, *, dimensions: bool) -> Data:
    prefix = edge("dimension:")
    return {
      **view(self.block),
      "account_id": self.targets("account")[0],
      "dimensions": {
        link.content.removeprefix(prefix): link.to_
        for link in self.links
        if link.content.startswith(prefix)
      }
      if dimensions
      else {},
    }


def require_node(
  nodes: dict[int, Node], identity: int, kind: str, book: int | None = None
) -> Node:
  node = nodes.get(identity)
  if node is None or node.block.resolver != resolver(kind):
    fail(kind, "not found", 404, id=identity)
  if book is not None and book not in node.targets("book"):
    fail(kind, "not found in this book", 404, id=identity)
  return node


class Graph:
  def __init__(self, uow: GraphUnitOfWork, *, restrict_references: bool = False):
    self.uow = uow
    self.restrict_references = restrict_references

  async def require_references(
    self, book: int, evidence: Iterable[int], dimensions: Iterable[dict[str, int]]
  ) -> None:
    """The Peer can link arbitrary Blocks. A scoped program cannot."""
    if not self.restrict_references:
      return
    targets = set(evidence)
    parties = set()
    for values in dimensions:
      targets.update(values.values())
      if party := values.get("party"):
        parties.add(party)
    for batch in batches(sorted(targets)):
      nodes = await self.nodes(batch)
      for identity in batch:
        node = nodes.get(identity)
        if (
          node is None
          or node.targets("book") != [book]
          or (identity in parties and node.block.resolver != resolver("party"))
        ):
          fail("reference", "not found in this book", 404)

  async def lock(self, key: str) -> None:
    await self.uow.blocks.acquire_transaction_lock(PREFIX + key)

  async def lock_book(self, book: int) -> None:
    await self.lock(f"book:{book}")

  async def block(self, block_id: int, kind: str, book: int | None = None) -> BlockModel:
    block = await self.uow.blocks.get(block_id)
    if block is None or block.resolver != resolver(kind):
      fail(kind, "not found", 404, id=block_id)
    if book is not None and not await self.uow.relations.get_outgoing_many(
      (block_id,), to_ids=(book,), content=edge("book")
    ):
      fail(kind, "not found in this book", 404, id=block_id)
    return block

  async def children(self, book: int, kind: str) -> tuple[BlockModel, ...]:
    return await self.uow.blocks.get_incoming_blocks(
      book, edge("book"), resolvers=(resolver(kind),)
    )

  async def nodes(
    self,
    ids: Iterable[int],
    *,
    members: Sequence[tuple[Sequence[int], str, Sequence[str]]] = (),
  ) -> dict[int, Node]:
    found: dict[int, Node] = {}
    for block, link in await self.uow.blocks.get_with_outgoing(
      tuple(sorted(set(ids))),
      members=[
        (targets, edge(label), tuple(map(resolver, kinds)))
        for targets, label, kinds in members
      ],
      content_prefix=PREFIX,
    ):
      node = found.setdefault(row_id(block), Node(block))
      if link is not None:
        node.links.append(link)
    return found

  async def write(self, block: BlockModel, data: Data) -> Data:
    block.content = encoded(data)
    await self.uow.blocks.save(block)
    return view(block)

  async def add(self, kind: str, data: Data, book: int | None = None) -> BlockModel:
    block = await self.uow.blocks.create(
      BlockForm(resolver=resolver(kind), content=encoded(data))
    )
    if book is not None:
      await self.links([(row_id(block), book, "book")])
    return block

  async def add_many(self, kind: str, items: Sequence[Data]) -> list[BlockModel]:
    return await self.add_blocks([(kind, item) for item in items])

  async def add_blocks(self, items: Sequence[tuple[str, Data]]) -> list[BlockModel]:
    result = []
    for batch in batches(items):
      result.extend(
        await self.uow.blocks.create_many(
          BlockForm(resolver=resolver(kind), content=encoded(item)) for kind, item in batch
        )
      )
    return result

  async def links(self, links: Sequence[tuple[int, int, str]]) -> None:
    for batch in batches(links):
      await self.uow.relations.create_many(
        RelationCreateForm(from_=origin, to_=target, content=edge(label))
        for origin, target, label in batch
      )

  async def outgoing(self, origins: Iterable[int], label: str, *, prefixed: bool = False):
    links = []
    for batch in batches(sorted(set(origins))):
      links.extend(
        await self.uow.relations.get_outgoing_many(
          batch,
          content=None if prefixed else edge(label),
          content_prefix=edge(label + ":") if prefixed else None,
        )
      )
    return links

  async def all(self, kind: str) -> list[Data]:
    return [view(row) for row in await self.uow.blocks.get_by_resolvers((resolver(kind),))]

  async def known_ids(self, ids: Iterable[int]) -> set[int]:
    result = set()
    for batch in batches(sorted(set(ids))):
      result.update(row_id(block) for block in await self.uow.blocks.get_many(batch))
    return result

  async def postings(
    self,
    transactions: Sequence[int],
    *,
    dimensions: bool = True,
    nodes: dict[int, Node] | None = None,
  ) -> dict[int, list[Data]]:
    if nodes is None:
      nodes = {}
      for batch in batches(transactions):
        nodes.update(await self.nodes(batch))
    owners = {
      posting: tx
      for tx in transactions
      if tx in nodes
      for posting in nodes[tx].targets("posting")
    }
    result: dict[int, list[Data]] = {tx: [] for tx in transactions}
    for batch in batches(list(owners)):
      for identity, node in (await self.nodes(batch)).items():
        result[owners[identity]].append(node.posting(dimensions=dimensions))
    for lines in result.values():
      lines.sort(key=lambda line: line["position"])
    return result

  async def append_postings(self, documents: Sequence[tuple[int, list[Data]]]) -> None:
    refs = [(tx, line) for tx, lines in documents for line in lines]
    blocks = await self.add_many(
      "posting", [row for _, lines in documents for row in posting_rows(lines)]
    )
    await self.links(
      [
        link
        for block, (tx, line) in zip(blocks, refs, strict=True)
        for link in posting_links(tx, row_id(block), line)
      ]
    )


def posting_rows(lines: list[Data]) -> list[Data]:
  return [
    {
      **{
        key: value
        for key, value in line.items()
        if key not in {"id", "account_id", "dimensions", "position"}
      },
      "position": position,
    }
    for position, line in enumerate(lines, 1)
  ]


def posting_links(tx: int, identity: int, line: Data) -> list[tuple[int, int, str]]:
  return [
    (tx, identity, "posting"),
    (identity, line["account_id"], "account"),
    *[
      (identity, target, "dimension:" + role) for role, target in line["dimensions"].items()
    ],
  ]
