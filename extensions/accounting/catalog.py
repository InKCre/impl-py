from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from importlib.resources import files
import json

from pydantic import ValidationError

from inkcre_core.schemas.info_base.block import BlockModel

from .domain import (
  Account,
  AccountPatch,
  Book,
  BookSettings,
  Commodity,
  Definition,
  Party,
  Problem,
  fail,
  issue,
)
from .graph import Data, Graph, Node, content, edge, require_node, resolver, row_id, view


def templates() -> dict[str, Data]:
  return {
    resource.name.removesuffix(".json"): json.loads(resource.read_text(encoding="utf-8"))
    for resource in files(__package__).joinpath("templates").iterdir()
    if resource.name.endswith(".json")
  }


@cache
def template_open_items() -> frozenset[tuple[str, str, str]]:
  """Suggest template defaults for older charts. Never infer or change their rules."""
  return frozenset(
    (row["code"], row["name"], row["category"])
    for template in templates().values()
    for row in template["accounts"]
    if row.get("open_items")
  )


def is_counterparty_account(account: Data, *, has_party: bool = False) -> bool:
  """Recognize accounts relevant to party balances independently of settlement."""
  return (
    account["category"] in {"asset", "liability"}
    and not account["cash"]
    and (
      account["open_items"]
      or has_party
      or (account["code"], account["name"], account["category"]) in template_open_items()
    )
  )


async def add_commodity(graph: Graph, book: int, request: Commodity) -> Data:
  body = request.model_dump()
  for existing in await graph.views(book, "commodity"):
    if (existing["namespace"], existing["code"]) == (request.namespace, request.code):
      if existing["unit"] != request.unit:
        fail("unit", "commodity already exists with a different unit", 409)
      return existing
  return view(await graph.add("commodity", body, book))


async def list_parties(graph: Graph, book: int) -> list[Data]:
  return await graph.views(book, "party")


async def add_party(graph: Graph, book: int, request: Party) -> Data:
  """Return the party with this name, creating it when the book has none."""
  for row in await list_parties(graph, book):
    if row["name"] == request.name:
      return row
  return view(await graph.add("party", request.model_dump(), book))


async def create_book(graph: Graph, body: Book) -> Data:
  values = body.model_dump(exclude={"template", "base_currency"})
  book, currency = await graph.add_blocks(
    [("book", values), ("commodity", body.base_currency.model_dump())]
  )
  identity, base = row_id(book), row_id(currency)
  await graph.links([(identity, base, "base_currency"), (base, identity, "book")])
  if body.template:
    await install_template(
      graph, identity, body.template, definitions_only=False, new_book_base=base
    )
  return {**view(book), "base_currency_id": base}


def book_view(node: Node) -> Data:
  return {**view(node.block), "base_currency_id": node.targets("base_currency")[0]}


async def list_books(graph: Graph) -> list[Data]:
  rows = await graph.uow.blocks.get_by_resolvers((resolver("book"),))
  ids = [row_id(row) for row in rows]
  nodes = await graph.nodes(ids, prefix="base_currency")
  return [book_view(require_node(nodes, identity, "book")) for identity in ids]


async def get_book(graph: Graph, book: int) -> Data:
  return book_view(await graph.node(book, "book", prefix="base_currency"))


async def change_book(graph: Graph, book: int, body: BookSettings) -> Data:
  node = await graph.node(book, "book", prefix="base_currency")
  await graph.write(
    node.block, {**content(node.block), **body.model_dump(exclude_none=True)}
  )
  return book_view(node)


def account_rows(nodes: dict[int, Node], book: int) -> list[Data]:
  rows = []
  for node in nodes.values():
    if node.block.resolver == resolver("account") and book in node.targets("book"):
      parents = node.targets("parent")
      rows.append(
        {
          **view(node.block),
          "parent_id": parents[-1] if parents else None,
          "commodity_id": node.targets("commodity")[-1],
        }
      )
  return sorted(rows, key=lambda item: (item["code"], item["id"]))


@dataclass
class BookContext:
  settings: Data
  accounts: dict[int, Data]
  periods: dict[str, Data]
  nodes: dict[int, Node]

  def commodity(self, identity: int) -> BlockModel:
    return require_node(self.nodes, identity, "commodity", self.settings["id"]).block


async def load_book(
  graph: Graph,
  book: int,
  *,
  ids: Iterable[int] = (),
  members: Sequence[tuple[Sequence[int], str, Sequence[str]]] = (),
) -> BookContext:
  nodes = await graph.nodes(
    (book, *ids), members=[((book,), "book", ("account", "period", "commodity")), *members]
  )
  settings = book_view(require_node(nodes, book, "book"))
  periods = {}
  for node in nodes.values():
    if node.block.resolver == resolver("period") and book in node.targets("book"):
      doc = view(node.block)
      periods[doc["key"]] = doc
  return BookContext(
    settings, {row["id"]: row for row in account_rows(nodes, book)}, periods, nodes
  )


async def list_accounts(graph: Graph, book: int) -> list[Data]:
  return account_rows(
    await graph.nodes((), members=[((book,), "book", ("account",))]), book
  )


async def account_tree(graph: Graph, book: int) -> list[Data]:
  by_parent = defaultdict(list)
  rows = await list_accounts(graph, book)
  for row in rows:
    by_parent[row["parent_id"]].append(row)
  for row in rows:
    row["children"] = by_parent[row["id"]]
  return by_parent[None]


async def add_account(graph: Graph, book: int, body: Account) -> Data:
  if any(row["code"] == body.code for row in await list_accounts(graph, book)):
    fail("code", "account code already exists in this book", 409)
  if body.parent_id is not None:
    await graph.block(body.parent_id, "account", book)
  commodity_id = body.commodity_id or (await get_book(graph, book))["base_currency_id"]
  await graph.block(commodity_id, "commodity", book)
  account = await graph.add(
    "account", body.model_dump(exclude={"parent_id", "commodity_id"}), book
  )
  links = [(row_id(account), commodity_id, "commodity")]
  if body.parent_id is not None:
    links.append((row_id(account), body.parent_id, "parent"))
  await graph.links(links)
  return {**view(account), "parent_id": body.parent_id, "commodity_id": commodity_id}


async def patch_account(graph: Graph, book: int, body: AccountPatch, identity: int) -> Data:
  from .ledger import account_activity

  block = await graph.block(identity, "account", book)
  before = content(block)
  after = {**before, **body.model_dump(exclude_unset=True)}
  try:
    merged = Account.model_validate(
      {key: value for key, value in after.items() if key in Account.model_fields}
    )
  except ValidationError as error:
    raise Problem(
      422,
      *(
        issue(".".join(map(str, item["loc"])) or "account", item["msg"])
        for item in error.errors()
      ),
    ) from error
  changed_role = next(
    (
      field
      for field in ("category", "cash", "open_items")
      if getattr(merged, field) != before[field]
    ),
    None,
  )
  if changed_role and await account_activity(graph, book, identity):
    fail(changed_role, "account has posted activity", 409)
  await graph.write(block, after)
  return next(row for row in await list_accounts(graph, book) if row["id"] == identity)


DEFINITION_FIELDS = ("id", "key", "name", "kind", "version", "origin", "comparison")


async def definitions(graph: Graph, book: int, *, detail: bool = True) -> list[Data]:
  if detail:
    return await graph.views(book, "report_definition")
  return await graph.uow.blocks.incoming_json_fields(
    book,
    edge("book"),
    resolver("report_definition"),
    filters=(),
    fields=DEFINITION_FIELDS[1:],
  )


async def write_definition(
  graph: Graph, book: int, body: Definition, identity: int | None = None
) -> Data:
  values = body.model_dump(mode="json")
  current = await definitions(graph, book)
  if any(row["key"] == body.key and row["id"] != identity for row in current):
    fail("key", "report key already exists in this book", 409)
  if identity is None:
    return view(await graph.add("report_definition", {**values, "version": 1}, book))
  row = await graph.block(identity, "report_definition", book)
  before = content(row)
  return await graph.write(
    row,
    {
      **values,
      "version": before["version"] + 1,
      "origin": before.get("origin"),
    },
  )


async def install_template(
  graph: Graph,
  book: int,
  key: str,
  *,
  definitions_only: bool = True,
  new_book_base: int | None = None,
) -> Data:
  template = templates().get(key)
  if template is None:
    fail("template", "not found", 404)
  current = (
    {row["key"] for row in await definitions(graph, book)}
    if new_book_base is None
    else set()
  )
  origin = {
    "template": key,
    "version": template["version"],
    "sources": template.get("sources", []),
  }
  models = []
  pending = []
  existing = {}
  base = new_book_base
  if not definitions_only:
    if base is None:
      base = (await get_book(graph, book))["base_currency_id"]
      existing = {row["code"]: row["id"] for row in await list_accounts(graph, book)}
    pending = [item for item in template["accounts"] if item["code"] not in existing]
    models = [
      Account.model_validate({k: v for k, v in item.items() if k != "parent_code"})
      for item in pending
    ]
  definitions_to_add = []
  for definition in template["definitions"]:
    model = Definition.model_validate(definition)
    if model.key not in current:
      definitions_to_add.append(
        {**model.model_dump(mode="json"), "version": 1, "origin": origin}
      )
  blocks = await graph.add_blocks(
    [
      *[
        ("account", model.model_dump(exclude={"parent_id", "commodity_id"}))
        for model in models
      ],
      *[("report_definition", values) for values in definitions_to_add],
    ]
  )
  account_blocks, definition_blocks = blocks[: len(models)], blocks[len(models) :]
  existing.update(
    {model.code: row_id(block) for model, block in zip(models, account_blocks, strict=True)}
  )
  links = [(row_id(block), book, "book") for block in definition_blocks]
  new_accounts = []
  for item, model in zip(pending, models, strict=True):
    identity = existing[model.code]
    assert base is not None
    links.extend([(identity, book, "book"), (identity, base, "commodity")])
    if parent := item.get("parent_code"):
      links.append((identity, existing[parent], "parent"))
    new_accounts.append(identity)
  await graph.links(links)
  return {
    "accounts": new_accounts,
    "definitions": [view(block) for block in definition_blocks],
  }
