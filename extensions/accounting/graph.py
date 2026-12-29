"""Accounting types and graph access inside the caller's unit of work."""

from collections.abc import Collection, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
import hashlib
from itertools import batched
import json
from typing import Any

from inkcre_core.persistence.info_base.uow import GraphUnitOfWork
from inkcre_core.schemas.info_base import BlockForm, BlockModel, row_id as row_id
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
type Data = dict[str, Any]


def resolver(kind: str) -> str:
  return f"{PREFIX}{kind}.v1"


def edge(label: str) -> str:
  return PREFIX + label


def content(block: BlockModel) -> Data:
  return json.loads(block.content)


def view(block: BlockModel) -> Data:
  return {"id": row_id(block), **content(block)}


def encoded(data: Data) -> str:
  return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def fingerprint(payload: Data) -> str:
  return hashlib.sha256(encoded(payload).encode()).hexdigest()


def batches[T](values: Iterable[T]) -> Iterable[tuple[T, ...]]:
  return batched(values, 2000)


@dataclass
class Node:
  block: BlockModel
  links: list[RelationModel] = field(default_factory=list)

  def targets(self, label: str) -> list[int]:
    return [link.to_block_id for link in self.links if link.content == edge(label)]

  def tagged(self, label: str) -> Iterable[tuple[str, RelationModel]]:
    prefix = edge(label)
    for link in self.links:
      if link.content.startswith(prefix):
        yield link.content.removeprefix(prefix), link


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

  async def node(
    self, identity: int, kind: str, book: int | None = None, *, prefix: str = ""
  ) -> Node:
    return require_node(await self.nodes((identity,), prefix=prefix), identity, kind, book)

  async def block(self, block_id: int, kind: str, book: int | None = None) -> BlockModel:
    return (await self.node(block_id, kind, book, prefix="book")).block

  async def children(self, book: int, kind: str, *others: str) -> tuple[BlockModel, ...]:
    return await self.uow.blocks.get_incoming_blocks(
      book, edge("book"), resolvers=tuple(map(resolver, (kind, *others)))
    )

  async def records(
    self, book: int, *kinds: str, dates: Collection[tuple[str, str]] | None = None
  ) -> Iterator[tuple[int, str, Data]]:
    names = {resolver(kind): kind for kind in kinds}
    rows = await self.uow.blocks.get_incoming_contents(
      book,
      edge("book"),
      resolvers=names.keys(),
      json_ranges=("date", dates) if dates is not None else None,
    )
    return ((identity, names[name], json.loads(raw)) for identity, name, raw in rows)

  async def views(self, book: int, kind: str) -> list[Data]:
    return [{"id": identity, **row} for identity, _, row in await self.records(book, kind)]

  async def write_many(self, documents: dict[int, Data]) -> None:
    await self.uow.blocks.update_contents(
      {key: encoded(data) for key, data in documents.items()}
    )

  async def nodes(
    self,
    ids: Iterable[int],
    *,
    members: Sequence[tuple[Sequence[int], str, Sequence[str]]] = (),
    prefix: str = "",
  ) -> dict[int, Node]:
    found: dict[int, Node] = {}
    for block, link in await self.uow.blocks.get_with_outgoing(
      set(ids),
      members=[
        (targets, edge(label), tuple(map(resolver, kinds)))
        for targets, label, kinds in members
      ],
      content_prefix=edge(prefix),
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
    return (await self.add_many(kind, [data], book))[0]

  async def add_many(
    self, kind: str, items: Sequence[Data], book: int | None = None
  ) -> list[BlockModel]:
    rows = await self.add_blocks((kind, item) for item in items)
    if book is not None:
      await self.links((row_id(row), book, "book") for row in rows)
    return rows

  async def add_blocks(self, items: Iterable[tuple[str, Data]]) -> list[BlockModel]:
    result = []
    for batch in batches(items):
      result.extend(
        await self.uow.blocks.create_many(
          BlockForm(resolver=resolver(kind), content=encoded(item)) for kind, item in batch
        )
      )
    return result

  async def links(self, links: Iterable[tuple[int, int, str]]) -> None:
    for batch in batches(links):
      await self.uow.relations.create_many(
        RelationCreateForm(from_block_id=origin, to_block_id=target, content=edge(label))
        for origin, target, label in batch
      )

  async def outgoing(self, origins: Iterable[int], label: str, *, prefixed: bool = False):
    return await self.uow.relations.get_outgoing_many(
      set(origins),
      content=None if prefixed else edge(label),
      content_prefix=edge(label + ":") if prefixed else None,
    )

  async def targets(
    self, origins: Collection[int], *labels: str
  ) -> tuple[dict[int, list[int]], ...]:
    targets = await self.uow.relations.outgoing_targets(origins, *map(edge, labels))
    return tuple(targets[edge(label)] for label in labels)

  async def postings(
    self, related: dict[int, list[int]], *, dimensions: bool = True
  ) -> dict[int, list[Data]]:
    owners = {posting: tx for tx, posts in related.items() for posting in posts}
    result: dict[int, list[Data]] = {tx: [] for tx in related}
    prefix = edge("dimension:")
    for batch in batches(owners):
      rows = await self.uow.blocks.content_with_targets(batch, PREFIX)
      for identity, (text, targets) in rows.items():
        tags = {
          key.removeprefix(prefix): values[-1]
          for key, values in targets.items()
          if dimensions and key.startswith(prefix)
        }
        line = {
          "id": identity,
          **json.loads(text),
          "account_id": targets[edge("account")][0],
          "dimensions": tags,
        }
        result[owners[identity]].append(line)
    for lines in result.values():
      lines.sort(key=lambda line: line["position"])
    return result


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
