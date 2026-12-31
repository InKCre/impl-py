"""Native reads of accounting records.

A Resolver interprets one Block and its bounded direct relations. Most records share
RecordResolver. A kind gets its own class only when its relations read differently.
Balances, reports and writes span many records and belong to the business modules.
"""

import json
from typing import ClassVar

from inkcre_core.business.info_base.resolver import Resolver, TextProjectionContext
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockModel

from .graph import PREFIX, TYPES, Data, Graph, Node, content, resolver, row_id
from .journal import read_voucher

SIDES = {"debit": "借", "credit": "贷"}
STATES = {
  "draft": "草稿",
  "held": "暂缓",
  "excluded": "已排除",
  "posted": "已记账",
  "void": "作废",
}
KINDS = {"profit_transfer": "结转损益"}


def voucher_number(data: Data) -> str:
  return f"{data.get('series', '')}{data['number']}" if data.get("number") else ""


def label(data: Data) -> str:
  """Name a record from its own content."""
  if "date" in data and "state" in data:
    parts = (data["date"], voucher_number(data), data.get("memo"))
  elif "revoked" in data:
    parts = ("核销", data["amount"], "已撤销" if data["revoked"] else None)
  else:
    parts = (data.get("code"), data.get("name") or data.get("memo") or data.get("key"))
  return " ".join(str(part) for part in parts if part)


def block_label(block: BlockModel) -> str | None:
  """Name accounting records. Other Blocks are named by their own Resolvers."""
  if block.resolver.startswith(PREFIX):
    return label(content(block)) or None
  metadata = block.file_metadata
  return metadata.filename if metadata else None


def reference(relation: str, direction: str, block: BlockModel) -> Data:
  return {
    "relation": relation,
    "direction": direction,
    "id": row_id(block),
    "resolver": block.resolver,
    "label": block_label(block),
  }


class RecordResolver(Resolver[Data, str], rso_type=resolver("record")):
  vector_index = False
  # Incoming edges to follow, with the kind they come from. Books, accounts and
  # parties collect edges without limit, so only kinds with a few name any.
  incoming: ClassVar[tuple[tuple[str, str], ...]] = ()

  async def _record(self, *, refresh: bool = False) -> Data:
    return json.loads(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True) -> Data:
    del materialize_missing
    record = await self._record(refresh=refresh)
    async with graph_uow(repeatable_read=True) as uow:
      graph = Graph(uow)
      nodes = await graph.nodes(
        (self.block_id,),
        members=[((self.block_id,), name, (kind,)) for name, kind in self.incoming],
      )
      return await self._solve(graph, record, nodes)

  async def _solve(self, graph: Graph, record: Data, nodes: dict[int, Node]) -> Data:
    return {**record, "links": await self._links(graph, nodes)}

  async def _links(
    self, graph: Graph, nodes: dict[int, Node], *, skip: str | None = None
  ) -> list[Data]:
    followed = {name for name, _ in self.incoming}
    found = [
      (link.content.removeprefix(PREFIX), "out", link.to_)
      for link in nodes[self.block_id].links
    ] + [
      (name, "in", identity)
      for identity, node in nodes.items()
      if identity != self.block_id
      for link in node.links
      if link.to_ == self.block_id
      and (name := link.content.removeprefix(PREFIX)) in followed
    ]
    found = sorted(item for item in found if item[0] != skip)
    blocks = await named_blocks(graph, {identity for _, _, identity in found})
    return [
      reference(name, direction, blocks[identity])
      for name, direction, identity in found
      if identity in blocks
    ]

  async def get_label(self, *, refresh: bool = False) -> str:
    return label(await self._record(refresh=refresh)) or str(self.block_id)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str | None:
    """Read this record's own words. Renaming a neighbor must not make them stale."""
    data = await self._record(refresh=refresh)
    pieces = [
      str(data[key])
      for key in ("name", "code", "memo", "reference", "original_number", "number")
      if data.get(key)
    ]
    if number := voucher_number(data):
      pieces.append(number)
    return " ".join(pieces) or None


async def named_blocks(graph: Graph, ids: set[int]) -> dict[int, BlockModel]:
  return {row_id(block): block for block in await graph.uow.blocks.get_many(ids)}


class PostingResolver(RecordResolver, rso_type=resolver("posting")):
  incoming = (
    ("posting", "transaction"),
    ("settlement_source", "settlement"),
    ("settlement_target", "settlement"),
  )


class VoucherResolver(RecordResolver, rso_type=resolver("transaction")):
  incoming = (("reverses", "transaction"),)

  async def _solve(self, graph: Graph, record: Data, nodes: dict[int, Node]) -> Data:
    # Postings have no meaning outside their voucher, so they are read as part of it.
    voucher = await read_voucher(graph, nodes[self.block_id])
    lines = voucher["lines"]
    blocks = await named_blocks(
      graph,
      {line["account_id"] for line in lines}
      | {target for line in lines for target in line["dimensions"].values()},
    )
    names = {identity: block_label(block) for identity, block in blocks.items()}
    return {
      **voucher,
      "lines": [
        {
          **line,
          "account": names.get(line["account_id"]),
          "dimension_names": {
            role: names.get(target) for role, target in line["dimensions"].items()
          },
        }
        for line in lines
      ],
      "links": await self._links(graph, nodes, skip="posting"),
    }

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str | None:
    """Read the voucher with its entries. The search index holds only its own words."""
    if context == "lexical":
      return await super().get_text(context=context, refresh=refresh)
    voucher = await self.get_solved_content(refresh=refresh)
    links = {(link["relation"], link["direction"]): link for link in voucher["links"]}
    currency = links["currency", "out"]["label"]
    rows: list[tuple[object, ...]] = [
      (
        label(voucher),
        STATES[voucher["state"]],
        KINDS.get(voucher["kind"]),
        voucher.get("reference"),
      )
    ]
    for title, key in (("原编号", "original_number"), ("作废原因", "void_reason")):
      if voucher.get(key):
        rows.append((title, voucher[key]))
    for review in voucher.get("review_history", []):
      rows.append(
        (
          "复核",
          STATES[review["previous"]],
          "→",
          STATES[review["state"]],
          review["reason"],
          review["actor"],
          review["at"],
        )
      )
    for title, direction in (("冲销", "out"), ("已被冲销", "in")):
      if link := links.get(("reverses", direction)):
        rows.append((title, link["label"], f"block:{link['id']}"))
    for line in voucher["lines"]:
      row = [SIDES[line["side"]], line["account"], line["value"], currency]
      if line.get("quantity") not in {None, line["value"]}:
        row += ["科目数量", line["quantity"]]
      # At a rate of 1 only the title tells the two currencies apart.
      if line.get("base_value") is not None:
        row += ["本位币", line["base_value"]]
      rows.append((*row, *line["dimension_names"].values(), line.get("memo")))
    return "\n".join(" ".join(str(part) for part in row if part) for row in rows)


for _kind in TYPES:
  if _kind not in {"posting", "transaction"}:
    type(
      _kind.title().replace("_", "") + "Resolver",
      (RecordResolver,),
      {},
      rso_type=resolver(_kind),
    )
