"""Accounting types and graph access inside the caller's unit of work."""

from collections.abc import Iterable, Sequence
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


class Graph:
  def __init__(self, uow: GraphUnitOfWork):
    self.uow = uow

  async def lock(self, key: str) -> None:
    await self.uow.blocks.acquire_transaction_lock(PREFIX + key)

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
    result = []
    for batch in batches(items):
      result.extend(
        await self.uow.blocks.create_many(
          BlockForm(resolver=resolver(kind), content=encoded(item)) for item in batch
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
    self, transactions: Sequence[int], *, dimensions: bool = True
  ) -> dict[int, list[Data]]:
    result: dict[int, list[Data]] = {tx: [] for tx in transactions}
    posting_owners = {}
    posting_data = {}
    for batch in batches(transactions):
      rows = await self.uow.relations.get_outgoing_blocks(batch, edge("posting"))
      for link, block in rows:
        posting_owners[row_id(block)] = link.from_
        posting_data[row_id(block)] = {**view(block), "dimensions": {}}
    for link in await self.outgoing(posting_data, "account"):
      posting_data[link.from_]["account_id"] = link.to_
    if dimensions:
      for link in await self.outgoing(posting_data, "dimension", prefixed=True):
        role = link.content.removeprefix(edge("dimension:"))
        posting_data[link.from_]["dimensions"][role] = link.to_
    for identity, line in posting_data.items():
      result[posting_owners[identity]].append(line)
    for lines in result.values():
      lines.sort(key=lambda line: line["position"])
    return result

  async def append_postings(self, documents: Sequence[tuple[int, list[Data]]]) -> None:
    rows = []
    refs = []
    for tx, lines in documents:
      for position, line in enumerate(lines, 1):
        rows.append(
          {
            **{
              key: value
              for key, value in line.items()
              if key not in {"id", "account_id", "dimensions", "position"}
            },
            "position": position,
          }
        )
        refs.append((tx, line))
    blocks = await self.add_many("posting", rows)
    links = []
    for block, (tx, line) in zip(blocks, refs, strict=True):
      links.extend(
        [(tx, row_id(block), "posting"), (row_id(block), line["account_id"], "account")]
      )
      links.extend(
        (row_id(block), target, "dimension:" + role)
        for role, target in line["dimensions"].items()
      )
    await self.links(links)
