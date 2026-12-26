"""Preview and apply an XML import, using the original file as an import receipt."""

from collections import Counter
from fractions import Fraction
import hashlib
from typing import Annotated, cast
from uuid import UUID

from pydantic import Field

from inkcre_core.business.info_base.files import (
  FILE_RESOLVER,
  FileError,
  read_file,
  store_file,
)
from inkcre_core.business.info_base.storage.postgresql import PostgreSQLBlobPointer
from inkcre_core.schemas.info_base.block import BlockModel

from .catalog import create_book, get_book, install_template, list_accounts
from .domain import (
  Amount,
  Book,
  Code,
  Commodity,
  ID,
  Input,
  Name,
  Problem,
  exact,
  fail,
  issue,
  period_for,
)
from .gnucash_xml import MAX_UPLOAD, Parsed, parse
from .graph import row_id, Data, Graph, batches, content, encoded, resolver
from .journal import amount_issues, assign_number, new_period, save_period
from .monthly import SUMMARY, Monthly, accepts_postings, period_documents


class ImportOptions(Input):
  book_id: ID | None = None
  name: Name = "GnuCash"
  base_currency: Code | None = None
  rates: Annotated[dict[Code, Amount], Field(max_length=10000)] = Field(
    default_factory=dict
  )
  retain_source: bool = True


def fingerprint(payload: Data) -> str:
  return hashlib.sha256(encoded(payload).encode()).hexdigest()


async def imported_book(graph: Graph, source: str) -> int | None:
  found = await graph.uow.blocks.find_json_field_many(
    (resolver("book"),), "gnucash_guid", (source,)
  )
  return row_id(found[0]) if found else None


def all_units(parsed: Parsed) -> dict[tuple[str, str], int]:
  units = dict(parsed.commodities)
  for account in parsed.accounts.values():
    if account["unit"]:
      units.setdefault(account["unit"], account["scu"] or 100)
  for tx in parsed.transactions.values():
    units.setdefault(tx["unit"], 100)
  for price in parsed.prices:
    units.setdefault(price["commodity"], 100)
    units.setdefault(price["currency"], 100)
  return units


def base_unit(parsed: Parsed, options: ImportOptions) -> tuple[str, str] | None:
  if options.base_currency:
    namespace, separator, code = options.base_currency.rpartition(":")
    return (namespace, code) if separator else ("CURRENCY", code)
  units = {tx["unit"] for tx in parsed.transactions.values() if tx["state"] == "posted"}
  if not units:
    units = {account["unit"] for account in parsed.accounts.values() if account["unit"]}
  return next(iter(units)) if len(units) == 1 else None


async def assess(graph: Graph, parsed: Parsed, options: ImportOptions):
  problems = list(parsed.issues)
  book = options.book_id or (
    await imported_book(graph, parsed.guid) if parsed.guid else None
  )
  existing = {}
  periods = {}
  accounts = {}
  base = base_unit(parsed, options)
  if book is not None:
    settings = await get_book(graph, book)
    member = content(await graph.block(book, "book"))
    if member.get("gnucash_guid") not in (None, parsed.guid):
      problems.append(issue("book_id", "book belongs to a different GnuCash source"))
    currency = content(await graph.block(settings["base_currency_id"], "commodity", book))
    established = currency["namespace"], currency["code"]
    if options.base_currency and base != established:
      problems.append(
        issue("base_currency", "requested base currency differs from the book")
      )
    base = established
    periods = await period_documents(graph, book)
    accounts = {
      row.get("external_guid"): row
      for row in await list_accounts(graph, book)
      if row.get("external_guid")
    }
    existing = {
      tx["external_guid"]: tx
      for row in await graph.children(book, "transaction")
      if (tx := content(row)).get("external_guid")
    }
  if base is None and not parsed.issues:
    problems.append(
      issue(
        "base_currency",
        "specify the base currency for a book without a single transaction currency",
      )
    )
  by_period = Counter()
  counts = Counter()
  posting_ids = set()
  for item in parsed.accounts.values():
    if item["parent"] and item["parent"] not in parsed.accounts:
      problems.append(
        issue("parent", "unknown parent account", guid=item["guid"], parent=item["parent"])
      )
    if item["scu"] <= 0 or item["scu"] > 10**12:
      problems.append(
        issue("commodity", "account minimum unit is out of range", guid=item["guid"])
      )
  seen = set()
  for guid in parsed.accounts:
    parents = set()
    cursor = guid
    while cursor in parsed.accounts and cursor not in seen:
      if cursor in parents:
        problems.append(issue("parent", "account parent cycle", guid=guid))
        break
      parents.add(cursor)
      cursor = parsed.accounts[cursor]["parent"]
    seen.update(parents)
  booked = {}
  if accounts:
    units = {
      row_id(row): (data["namespace"], data["code"])
      for row in await graph.children(cast(int, book), "commodity")
      if (data := content(row))
    }
    booked = {guid: units[row["commodity_id"]] for guid, row in accounts.items()}
  # An account that states no commodity keeps the book's, or takes the base currency.
  account_units = {
    guid: item["unit"] or booked.get(guid, base) for guid, item in parsed.accounts.items()
  }
  problems.extend(
    issue("commodity", "account commodity differs from the book", guid=guid)
    for guid, unit in account_units.items()
    if unit != booked.get(guid, unit)
  )
  rates = {}
  for guid, doc in parsed.transactions.items():
    month = period_for(doc["date"])
    by_period[month] += 1
    if doc["state"] == "void":
      counts["void"] += 1
    previous = existing.get(guid)
    if previous is not None:
      if previous["source_fingerprint"] == fingerprint(doc):
        if guid in options.rates and Fraction(options.rates[guid]) != Fraction(
          previous.get("exchange_rate") or "1"
        ):
          problems.append(
            issue("rates", "posted voucher has a different exchange rate", guid=guid)
          )
        counts["unchanged"] += 1
      else:
        problems.append(issue("transactions", "posted source GUID has changed", guid=guid))
      continue
    counts["new"] += 1
    if doc["state"] == "posted" and not accepts_postings(periods, month):
      problems.append(issue("date", "accounting period is closed", guid=guid, period=month))
    if doc["state"] == "posted":
      commodities = [account_units.get(line["account_guid"]) for line in doc["lines"]]
      problems.extend(
        {**problem, "guid": guid}
        for problem in amount_issues(doc["lines"], commodities, doc["unit"])
      )
    for index, line in enumerate(doc["lines"], 1):
      split = line["external_guid"]
      if split in posting_ids:
        problems.append(
          issue("lines", "duplicate split GUID", guid=guid, line=index, split=split)
        )
      posting_ids.add(split)
      account = parsed.accounts.get(line["account_guid"])
      if account is None:
        problems.append(
          issue(
            "account_id",
            "unknown account GUID",
            guid=guid,
            line=index,
            account_guid=line["account_guid"],
          )
        )
      elif doc["state"] == "posted" and (
        not account["postable"] or accounts.get(account["guid"], {}).get("inactive")
      ):
        # GnuCash permits posts on an account made a placeholder later. Preserve
        # historical postings. A locally disabled account needs operator intervention.
        if (
          not account["postable"]
          and account["kind"] != "ROOT"
          and account["guid"] not in accounts
        ):
          account["postable"] = True
          parsed.unsupported["historically_posted_placeholder"] += 1
        else:
          problems.append(
            issue(
              "account_id",
              "historical posting uses a disabled account",
              guid=guid,
              line=index,
            )
          )
    if base is not None and doc["unit"] != base and doc["state"] == "posted":
      rate = Fraction(options.rates[guid]) if guid in options.rates else None
      if rate is None or rate <= 0:
        problems.append(
          issue(
            "exchange_rate",
            "positive rate to the base currency is required",
            guid=guid,
            currency=list(doc["unit"]),
          )
        )
      else:
        rates[guid] = rate
    elif guid in options.rates and Fraction(options.rates[guid]) != 1:
      problems.append(issue("rates", "base currency rate must be one", guid=guid))
  for guid in sorted(options.rates.keys() - parsed.transactions.keys()):
    problems.append(issue("rates", "rate references an unknown transaction", guid=guid))
  overview = {
    "source_guid": parsed.guid,
    "book_id": book,
    "base_currency": ":".join(base) if base else None,
    "accounts": len(parsed.accounts),
    "commodities": [list(unit) for unit in sorted(all_units(parsed))],
    "transactions": len(parsed.transactions),
    "postings": sum(len(doc["lines"]) for doc in parsed.transactions.values()),
    "prices": len(parsed.prices),
    "parties": len(parsed.parties),
    "periods": dict(sorted(by_period.items())),
    "counts": dict(counts),
    "unsupported": dict(parsed.unsupported),
    "issues": problems,
    "can_commit": not problems,
  }
  return overview, base, existing, rates


async def stage_source(graph: Graph, raw: bytes, options: ImportOptions) -> int:
  compressed = raw.startswith(b"\x1f\x8b")
  source = await store_file(
    graph.uow,
    raw,
    "gnucash.xml.gz" if compressed else "gnucash.xml",
    "application/gzip" if compressed else "application/xml",
  )
  receipt = await graph.add(
    "import", {"options": options.model_dump(), "preview": None, "result": None}
  )
  await graph.links([(row_id(receipt), row_id(source), "source_file")])
  return row_id(receipt)


async def inspect_preview(graph: Graph, identity: int) -> Data:
  import asyncio

  receipt = await graph.block(identity, "import")
  state = content(receipt)
  source = await source_block(graph, identity)
  parsed = await asyncio.to_thread(parse, await source_bytes(graph, source))
  overview, _, _, _ = await assess(
    graph, parsed, ImportOptions.model_validate(state["options"])
  )
  if any(item["field"] == "file" for item in overview["issues"]):
    raise Problem(422, *overview["issues"])
  preview = {"source_file_id": row_id(source), **overview}
  await graph.write(receipt, {**state, "preview": preview})
  return {"id": identity, **preview}


async def source_block(graph: Graph, job: int):
  await graph.block(job, "import")
  files = await graph.outgoing((job,), "source_file")
  if not files:
    fail("source_file", "source file was discarded", 404)
  source = await graph.uow.blocks.get(files[0].to_block_id)
  if source is None or source.resolver not in {FILE_RESOLVER, resolver("source_file")}:
    fail("source_file", "source file is missing", 404)
  return source


def _source_blob(source: BlockModel) -> UUID:
  if source.resolver == FILE_RESOLVER:
    return PostgreSQLBlobPointer.model_validate_json(source.storage_pointer).blob_id
  return UUID(content(source)["blob_id"])


async def source_bytes(graph: Graph, source: BlockModel) -> bytes:
  if source.resolver == FILE_RESOLVER:
    try:
      return await read_file(graph.uow, source, max_bytes=MAX_UPLOAD)
    except FileError as error:
      fail("source_file", str(error), 404)
  raw = await graph.uow.storage.read_blob(_source_blob(source), max_bytes=MAX_UPLOAD)
  if raw is None:
    fail("source_file", "source file is missing", 404)
  return raw


async def import_commodities(
  graph: Graph, book: int, parsed: Parsed
) -> dict[tuple[str, str], int]:
  current = {
    (data["namespace"], data["code"]): row_id(row)
    for row in await graph.children(book, "commodity")
    if (data := content(row))
  }
  missing = [
    (unit, count)
    for unit, count in sorted(all_units(parsed).items())
    if unit not in current
  ]
  rows = await graph.add_many(
    "commodity",
    [{"namespace": space, "code": code, "unit": count} for (space, code), count in missing],
  )
  await graph.links([(row_id(row), book, "book") for row in rows])
  current.update({unit: row_id(row) for (unit, _), row in zip(missing, rows, strict=True)})
  return current


async def import_accounts(
  graph: Graph, book: int, parsed: Parsed, units: dict, default: int
):
  current = await list_accounts(graph, book)
  accounts = {
    row["external_guid"]: row["id"] for row in current if row.get("external_guid")
  }
  codes = {row["code"] for row in current}
  pending = [row for row in parsed.accounts.values() if row["guid"] not in accounts]
  values = []
  for data in pending:
    code = data["source_code"] or f"gnc-{data['guid']}"
    while code in codes:
      code += "~"
    codes.add(code)
    values.append(
      {
        **{
          key: data[key]
          for key in (
            "name",
            "category",
            "postable",
            "cash",
            "open_items",
            "inactive",
            "cash_flow",
            "scu",
            "lots",
          )
        },
        "code": code,
        "external_guid": data["guid"],
        "source_code": data["source_code"],
        "source_type": data["kind"],
      }
    )
  rows = await graph.add_many("account", values)
  accounts.update(
    {data["guid"]: row_id(row) for data, row in zip(pending, rows, strict=True)}
  )
  links = []
  for row, data in zip(rows, pending, strict=True):
    links.extend(
      [
        (row_id(row), book, "book"),
        (row_id(row), units.get(data["unit"], default), "commodity"),
      ]
    )
    if data["parent"]:
      links.append((row_id(row), accounts[data["parent"]], "parent"))
  await graph.links(links)
  return accounts


async def import_parties(graph: Graph, book: int, parsed: Parsed) -> dict[str, int]:
  parties = {
    data["guid"]: row_id(row)
    for row in await graph.children(book, "party")
    if "guid" in (data := content(row))
  }
  pending = [item for key, item in parsed.parties.items() if key not in parties]
  rows = await graph.add_many("party", pending)
  await graph.links([(row_id(row), book, "book") for row in rows])
  parties.update(
    {item["guid"]: row_id(row) for item, row in zip(pending, rows, strict=True)}
  )
  return parties


async def import_prices(graph: Graph, parsed: Parsed, units: dict) -> None:
  by_pair: dict[tuple[int, int], dict[str, str]] = {}
  links = []
  for price in parsed.prices:
    source, target = units[price["commodity"]], units[price["currency"]]
    pair = source, target
    if pair not in by_pair:
      by_pair[pair] = {
        link.content.split(":", 2)[1]: link.content
        for link in await graph.outgoing((source,), "price", prefixed=True)
        if link.to_block_id == target
      }
    label = f"price:{price['guid']}:" + encoded(
      {k: price[k] for k in ("value", "at", "source", "type")}
    )
    if price["guid"] not in by_pair[pair]:
      links.append((source, target, label))
      by_pair[pair][price["guid"]] = label
  await graph.links(links)


async def import_transactions(  # noqa: PLR0913
  graph: Graph,
  book: int,
  parsed: Parsed,
  existing: dict,
  rates: dict,
  units: dict,
  accounts: dict,
  parties: dict,
  source: int | None,
):
  periods = await period_documents(graph, book)
  cash = {account["id"] for account in await list_accounts(graph, book) if account["cash"]}
  dirty_periods = set()
  summaries: dict[str, Monthly] = {}
  lot_owners = {}
  for account in parsed.accounts.values():
    for lot in account["lots"]:
      flags = lot["slots"]
      invoice = flags.get("gncInvoice", {})
      invoice_guid = invoice.get("invoice-guid") if isinstance(invoice, dict) else None
      owner_guid = flags.get("owner-guid")
      if isinstance(invoice_guid, str) and not owner_guid:
        owner_guid = parsed.invoice_owners.get(invoice_guid)
      if isinstance(owner_guid, str) and owner_guid in parties:
        lot_owners[lot["guid"]] = parties[owner_guid]
  pending = sorted(
    (doc for guid, doc in parsed.transactions.items() if guid not in existing),
    key=lambda doc: (doc["date"], doc["guid"]),
  )
  for batch in batches(pending):
    values = []
    for doc in batch:
      period = period_for(doc["date"])
      sequence = None
      if doc["state"] == "posted":
        if period not in periods:
          periods[period] = new_period(period)
        dirty_periods.add(period)
        sequence = assign_number(periods[period], "导")
        if period not in summaries and SUMMARY in periods[period]:
          summaries[period] = Monthly(periods[period][SUMMARY])
      rate = rates.get(doc["guid"])
      values.append(
        {
          **{
            key: doc[key]
            for key in (
              "date",
              "memo",
              "kind",
              "state",
              "original_number",
              "void_reason",
              "slots",
            )
          },
          "external_guid": doc["guid"],
          "source_fingerprint": fingerprint(doc),
          "series": "导",
          "number": sequence,
          "exchange_rate": exact(rate) if rate else None,
          "adjustment": None,
        }
      )
    blocks = await graph.add_many("transaction", values)
    links = []
    posting_docs = []
    for block, doc in zip(blocks, batch, strict=True):
      links.extend(
        [(row_id(block), book, "book"), (row_id(block), units[doc["unit"]], "currency")]
      )
      if source is not None:
        links.append((row_id(block), source, "evidence"))
      rate = rates.get(doc["guid"], Fraction(1))
      lines = []
      for line in doc["lines"]:
        party = lot_owners.get(line["lot"])
        lines.append(
          {
            **{key: value for key, value in line.items() if key != "account_guid"},
            "account_id": accounts[line["account_guid"]],
            "dimensions": {"party": party} if party else {},
            "base_value": exact(Fraction(line["value"]) * rate)
            if doc["state"] == "posted"
            else None,
          }
        )
      if doc["state"] == "posted" and (month := period_for(doc["date"])) in summaries:
        summaries[month].add(doc, lines, cash)
      posting_docs.append((row_id(block), lines))
    await graph.links(links)
    await graph.append_postings(posting_docs)
  for period in sorted(dirty_periods):
    if period in summaries:
      periods[period][SUMMARY] = summaries[period].dump()
    await save_period(graph, book, periods[period])


async def commit(graph: Graph, job: int, rates: dict[str, str]) -> Data:
  import asyncio

  receipt = await graph.block(job, "import")
  state = content(receipt)
  if state["result"] is not None:
    if rates and rates != state["commit_rates"]:
      fail("rates", "this import was already committed with different rates", 409)
    return state["result"]
  source = await source_block(graph, job)
  raw = await source_bytes(graph, source)
  parsed = await asyncio.to_thread(parse, raw)
  options = ImportOptions.model_validate(
    {**state["options"], "rates": {**state["options"]["rates"], **rates}}
  )
  await graph.lock("source:" + parsed.guid)
  known_book = await imported_book(graph, parsed.guid)
  if known_book is not None and options.book_id not in (None, known_book):
    fail("book_id", "this source is already linked to a different book", 409)
  book = options.book_id or known_book
  if book is not None:
    await graph.lock_book(book)
  overview, base, existing, applied_rates = await assess(graph, parsed, options)
  if not overview["can_commit"]:
    raise Problem(409, *overview["issues"])
  if book is None:
    assert base is not None
    namespace, code = base
    settings = await create_book(
      graph,
      Book(
        name=options.name,
        entity=options.name,
        base_currency=Commodity(
          namespace=namespace, code=code, unit=all_units(parsed).get(base, 100)
        ),
      ),
    )
    book = settings["id"]
    await install_template(graph, book, "general")
  else:
    settings = await get_book(graph, book)
  book_row = await graph.block(book, "book")
  await graph.write(book_row, {**content(book_row), "gnucash_guid": parsed.guid})
  units = await import_commodities(graph, book, parsed)
  account_ids = await import_accounts(
    graph, book, parsed, units, settings["base_currency_id"]
  )
  parties = await import_parties(graph, book, parsed)
  await import_prices(graph, parsed, units)
  await import_transactions(
    graph,
    book,
    parsed,
    existing,
    applied_rates,
    units,
    account_ids,
    parties,
    row_id(source) if options.retain_source else None,
  )
  if options.retain_source:
    await graph.links([(row_id(source), book, "book")])
  else:
    await graph.uow.storage.delete_blob(_source_blob(source))
    await graph.uow.blocks.delete(row_id(source))
  result = {
    "id": job,
    **overview,
    "book_id": book,
    "source_file_id": row_id(source) if options.retain_source else None,
  }
  await graph.write(receipt, {**state, "result": result, "commit_rates": rates})
  return result
