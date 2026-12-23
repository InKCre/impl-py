from collections import defaultdict
from importlib.resources import files
import json

from pydantic import ValidationError

from .domain import (
  Account,
  AccountPatch,
  Book,
  BookSettings,
  Commodity,
  Definition,
  Problem,
  fail,
  issue,
)
from .graph import row_id, Data, Graph, content, view


def templates() -> dict[str, Data]:
  return {
    resource.name.removesuffix(".json"): json.loads(resource.read_text(encoding="utf-8"))
    for resource in files(__package__).joinpath("templates").iterdir()
    if resource.name.endswith(".json")
  }


async def add_commodity(graph: Graph, book: int, request: Commodity) -> Data:
  body = request.model_dump()
  for row in await graph.children(book, "commodity"):
    existing = content(row)
    if (existing["namespace"], existing["code"]) == (request.namespace, request.code):
      if existing["unit"] != request.unit:
        fail("unit", "commodity already exists with a different unit", 409)
      return view(row)
  return view(await graph.add("commodity", body, book))


async def create_book(graph: Graph, body: Book) -> Data:
  values = body.model_dump(exclude={"template", "base_currency"})
  book = await graph.add("book", values)
  currency = await add_commodity(graph, row_id(book), body.base_currency)
  await graph.links([(row_id(book), currency["id"], "base_currency")])
  if body.template:
    await install_template(graph, row_id(book), body.template, definitions_only=False)
  return {**view(book), "base_currency_id": currency["id"]}


async def get_book(graph: Graph, book: int) -> Data:
  block = await graph.block(book, "book")
  edges = await graph.outgoing((book,), "base_currency")
  return {**view(block), "base_currency_id": edges[0].to_}


async def change_book(graph: Graph, book: int, body: BookSettings) -> Data:
  block = await graph.block(book, "book")
  await graph.write(block, {**content(block), **body.model_dump(exclude_none=True)})
  return await get_book(graph, book)


async def list_accounts(graph: Graph, book: int) -> list[Data]:
  rows = [view(row) for row in await graph.children(book, "account")]
  ids = [row["id"] for row in rows]
  parents = {link.from_: link.to_ for link in await graph.outgoing(ids, "parent")}
  commodities = {link.from_: link.to_ for link in await graph.outgoing(ids, "commodity")}
  return [
    {**row, "parent_id": parents.get(row["id"]), "commodity_id": commodities[row["id"]]}
    for row in sorted(rows, key=lambda item: (item["code"], item["id"]))
  ]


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


async def patch_account(graph: Graph, book: int, identity: int, body: AccountPatch) -> Data:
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
    (field for field in ("category", "cash") if getattr(merged, field) != before[field]),
    None,
  )
  if changed_role and await account_activity(graph, book, identity):
    fail(changed_role, "account has posted activity", 409)
  await graph.write(block, after)
  return next(row for row in await list_accounts(graph, book) if row["id"] == identity)


async def definitions(graph: Graph, book: int) -> list[Data]:
  return [view(row) for row in await graph.children(book, "report_definition")]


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
  graph: Graph, book: int, key: str, *, definitions_only: bool = True
) -> Data:
  template = templates().get(key)
  if template is None:
    fail("template", "not found", 404)
  current = {row["key"] for row in await definitions(graph, book)}
  origin = {
    "template": key,
    "version": template["version"],
    "sources": template.get("sources", []),
  }
  new_accounts = []
  if not definitions_only:
    base = (await get_book(graph, book))["base_currency_id"]
    existing = {row["code"]: row["id"] for row in await list_accounts(graph, book)}
    pending = [item for item in template["accounts"] if item["code"] not in existing]
    models = [
      Account.model_validate({k: v for k, v in item.items() if k != "parent_code"})
      for item in pending
    ]
    blocks = await graph.add_many(
      "account",
      [model.model_dump(exclude={"parent_id", "commodity_id"}) for model in models],
    )
    existing.update(
      {model.code: row_id(block) for model, block in zip(models, blocks, strict=True)}
    )
    links = []
    for item, model in zip(pending, models, strict=True):
      identity = existing[model.code]
      links.extend([(identity, book, "book"), (identity, base, "commodity")])
      if parent := item.get("parent_code"):
        links.append((identity, existing[parent], "parent"))
      new_accounts.append(identity)
    await graph.links(links)
  created = []
  for definition in template["definitions"]:
    model = Definition.model_validate(definition)
    if model.key not in current:
      created.append(
        view(
          await graph.add(
            "report_definition",
            {**model.model_dump(mode="json"), "version": 1, "origin": origin},
            book,
          )
        )
      )
  return {"accounts": new_accounts, "definitions": created}
