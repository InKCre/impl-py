"""Read GnuCash v2 records without retaining the XML tree."""

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
import gzip
from io import BytesIO
import re
from xml.etree.ElementTree import Element, ParseError, TreeBuilder
import zlib

from defusedxml.ElementTree import XMLParser  # pyrefly: ignore [untyped-import]

from .domain import exact, issue
from .graph import Data

MAX_UPLOAD = 64 * 1024 * 1024
MAX_XML = 128 * 1024 * 1024
MAX_DEPTH = 48
URI = "http://www.gnucash.org/XML/"
NUM = re.compile(r"[+-]?[0-9]{1,30}/[+-]?[0-9]{1,30}")


def tag(group: str, key: str) -> str:
  return f"{{{URI}{group}}}{key}"


def text(xml: Element, namespace: str, name: str, default: str | None = None) -> str:
  result = (xml.findtext(tag(namespace, name)) or "").strip()
  if result:
    return result
  if default is not None:
    return default
  raise ValueError(f"missing {namespace}:{name}")


def child(xml: Element, namespace: str, name: str) -> Element:
  node = xml.find(tag(namespace, name))
  if node is None:
    raise ValueError(f"missing {namespace}:{name}")
  return node


def commodity(xml: Element) -> tuple[str, str]:
  space = text(xml, "cmdty", "space")
  return "CURRENCY" if space == "ISO4217" else space, text(xml, "cmdty", "id")


def amount(value: str) -> Fraction:
  if not NUM.fullmatch(value):
    raise ValueError("invalid GnuCash numeric")
  numerator, denominator = map(int, value.split("/"))
  if denominator < 0:
    return Fraction(numerator * -denominator)
  return Fraction(numerator, denominator)


def slots(xml: Element, namespace: str) -> Data:
  def read_slot(element: Element) -> tuple[str, str | dict]:
    key = text(element, "slot", "key")
    node = child(element, "slot", "value")
    if node.get("type") == "frame":
      return key, dict(read_slot(part) for part in node.findall("slot"))
    return key, (node.text or "").strip()

  return dict(read_slot(item) for item in xml.findall(f"{tag(namespace, 'slots')}/slot"))


ACCOUNT_TYPES = {
  **dict.fromkeys(
    ("BANK", "CASH", "ASSET", "STOCK", "MUTUAL", "RECEIVABLE", "CURRENCY"), "asset"
  ),
  **dict.fromkeys(("CREDIT", "LIABILITY", "PAYABLE"), "liability"),
  **dict.fromkeys(("ROOT", "EQUITY", "TRADING"), "equity"),
  "INCOME": "income",
  "EXPENSE": "expense",
}


@dataclass
class Parsed:
  guid: str = ""
  commodities: dict[tuple[str, str], int] = field(default_factory=dict)
  accounts: dict[str, Data] = field(default_factory=dict)
  transactions: dict[str, Data] = field(default_factory=dict)
  parties: dict[str, Data] = field(default_factory=dict)
  invoice_owners: dict[str, str] = field(default_factory=dict)
  prices: list[Data] = field(default_factory=list)
  unsupported: Counter[str] = field(default_factory=Counter)
  issues: list[Data] = field(default_factory=list)


def read_account(xml: Element) -> Data:
  kind = text(xml, "act", "type")
  category = ACCOUNT_TYPES.get(kind)
  if category is None:
    raise ValueError(f"unsupported account type {kind}")
  flags = slots(xml, "act")
  unit = xml.find(tag("act", "commodity"))
  lots = [
    {
      "guid": text(lot, "lot", "id"),
      "closed": text(lot, "lot", "closed", "0") == "1",
      "slots": slots(lot, "lot"),
    }
    for lot in xml.findall(f"{tag('act', 'lots')}/{tag('gnc', 'lot')}")
  ]
  return {
    "guid": text(xml, "act", "id"),
    "name": text(xml, "act", "name"),
    "source_code": text(xml, "act", "code", ""),
    "kind": kind,
    "category": category,
    "postable": str(flags.get("placeholder", "")).lower() not in {"1", "true", "yes"}
    and kind != "ROOT",
    "cash": kind in {"CASH", "BANK"},
    "open_items": kind in {"RECEIVABLE", "PAYABLE"},
    "inactive": False,
    "cash_flow": None,
    "parent": text(xml, "act", "parent", ""),
    "unit": commodity(unit) if unit is not None else None,
    "scu": int(text(xml, "act", "commodity-scu", "100")),
    "lots": lots,
  }


def read_transaction(xml: Element) -> Data:
  flags = slots(xml, "trn")
  lines = []
  for split in child(xml, "trn", "splits").findall(tag("trn", "split")):
    value = amount(text(split, "split", "value"))
    quantity = amount(text(split, "split", "quantity"))
    side = "debit" if value > 0 or (not value and quantity >= 0) else "credit"
    sign = 1 if side == "debit" else -1
    lines.append(
      {
        "external_guid": text(split, "split", "id"),
        "account_guid": text(split, "split", "account"),
        "side": side,
        "value": exact(value * sign),
        "quantity": exact(quantity * sign),
        "memo": text(split, "split", "memo", ""),
        "cash_flow": None,
        "reconcile_state": text(split, "split", "reconciled-state"),
        "lot": text(split, "split", "lot", ""),
        "reconcile_date": split.findtext(
          f"{tag('split', 'reconcile-date')}/{tag('ts', 'date')}"
        ),
        "slots": slots(split, "split"),
      }
    )
  if not lines:
    raise ValueError("transaction has no splits")
  void = "void-time" in flags or any(line["reconcile_state"] == "v" for line in lines)
  return {
    "guid": text(xml, "trn", "id"),
    "memo": text(xml, "trn", "description", ""),
    "date": date.fromisoformat(
      text(child(xml, "trn", "date-posted"), "ts", "date")[:10]
    ).isoformat(),
    "original_number": text(xml, "trn", "num", ""),
    "unit": commodity(child(xml, "trn", "currency")),
    "kind": "profit_transfer"
    if str(flags.get("book_closing", "")).lower() in {"1", "true", "yes"}
    else "normal",
    "state": "void" if void else "posted",
    "void_reason": flags.get("void-reason"),
    "slots": flags,
    "lines": lines,
  }


def read_price(xml: Element) -> Data:
  value = amount(text(xml, "price", "value"))
  if value <= 0:
    raise ValueError("price must be positive")
  return {
    "guid": text(xml, "price", "id"),
    "commodity": commodity(child(xml, "price", "commodity")),
    "currency": commodity(child(xml, "price", "currency")),
    "at": text(child(xml, "price", "time"), "ts", "date"),
    "value": exact(value),
    "source": text(xml, "price", "source", ""),
    "type": text(xml, "price", "type", ""),
  }


PARTIES = {"GncCustomer": "cust", "GncVendor": "vendor", "GncEmployee": "employee"}
UNSUPPORTED = {
  "GncInvoice",
  "schedxaction",
  "budget",
  "template-transactions",
  "GncJob",
  "GncOrder",
  "GncBillTerm",
  "GncTaxTable",
}


def unique(records: dict, data: Data) -> None:
  guid = data["guid"]
  if guid in records:
    raise ValueError(f"duplicate GUID {guid}")
  records[guid] = data


BOOK = tag("gnc", "book")
OMITTED = {tag("gnc", name): name for name in UNSUPPORTED}


def read_guid(parsed: Parsed, node: Element):
  parsed.guid = (node.text or "").strip()


def read_commodity(parsed: Parsed, node: Element):
  unit = int(text(node, "cmdty", "fraction", "100"))
  if not 1 <= unit <= 10**12:
    raise ValueError("invalid commodity fraction")
  parsed.commodities[commodity(node)] = unit


def read_party(parsed: Parsed, node: Element):
  name = node.tag.rsplit("}", 1)[-1]
  namespace = PARTIES[name]
  unique(
    parsed.parties,
    {
      "guid": text(node, namespace, "guid"),
      "kind": name,
      "name": text(node, namespace, "name", text(node, namespace, "username", "")),
      "external_number": text(node, namespace, "id", ""),
      "active": text(node, namespace, "active", "1") == "1",
      "slots": slots(node, namespace),
    },
  )


def read_invoice(parsed: Parsed, node: Element):
  owner = node.find(tag("invoice", "owner"))
  if owner is not None:
    guid = text(node, "invoice", "guid")
    parsed.invoice_owners[guid] = text(owner, "owner", "id", "")


RECORDS: dict[tuple[str, ...], Callable[[Parsed, Element], None]] = {
  (BOOK, tag("book", "id")): read_guid,
  (BOOK, tag("gnc", "account")): lambda p, e: unique(p.accounts, read_account(e)),
  (BOOK, tag("gnc", "transaction")): lambda p, e: unique(
    p.transactions, read_transaction(e)
  ),
  (BOOK, tag("gnc", "pricedb"), "price"): lambda p, e: p.prices.append(read_price(e)),
  (BOOK, tag("gnc", "commodity")): read_commodity,
  (BOOK, tag("gnc", "GncInvoice")): read_invoice,
  **{(BOOK, tag("gnc", name)): read_party for name in PARTIES},
}


class _BookReader:
  """Materialize only records we import, never entire budgets or templates."""

  def __init__(self, parsed: Parsed):
    self.parsed = parsed
    self.path: list[str] = []
    self.books = 0
    self.tree: TreeBuilder | None = None

  def start(self, name: str, attrs: dict[str, str]):
    self.path.append(name)
    if len(self.path) > MAX_DEPTH:
      raise ValueError("XML exceeds the nesting limit")
    if self.tree is not None:
      self.tree.start(name, attrs)
    elif self.path == ["gnc-v2", BOOK]:
      self.books += 1
    elif handler := RECORDS.get(tuple(self.path[1:])):
      self.handler = handler
      self.tree = TreeBuilder()
      self.record = self.tree.start(name, attrs)

  def data(self, text: str):
    if self.tree is not None:
      self.tree.data(text)

  def end(self, name: str):
    self.path.pop()
    if len(self.path) == 2 and self.path[1] == BOOK and name in OMITTED:
      self.parsed.unsupported[OMITTED[name]] += 1
    if self.tree is None:
      return
    node = self.tree.end(name)
    if node is self.record:
      self.tree = None
      try:
        self.handler(self.parsed, node)
      except (ValueError, ZeroDivisionError) as error:
        self.parsed.issues.append(issue(name.rsplit("}", 1)[-1], str(error)))

  def close(self):
    if self.books != 1 or not self.parsed.guid:
      raise ValueError("expected exactly one GnuCash XML v2 book with an ID")


def parse(raw: bytes) -> Parsed:
  parsed = Parsed()
  if len(raw) > MAX_UPLOAD:
    parsed.issues.append(issue("file", "compressed upload exceeds the size limit"))
    return parsed
  parser = XMLParser(
    target=_BookReader(parsed), forbid_dtd=True, forbid_entities=True, forbid_external=True
  )
  try:
    with BytesIO(raw) as payload:
      stream = gzip.GzipFile(fileobj=payload) if raw.startswith(b"\x1f\x8b") else payload
      remaining = MAX_XML
      with stream:
        while data := stream.read(min(16 * 1024, remaining + 1)):
          remaining -= len(data)
          if remaining < 0:
            raise ValueError("decompressed XML exceeds the size limit")
          parser.feed(data)
        parser.close()
  except (ParseError, LookupError, ValueError, OSError, EOFError, zlib.error) as error:
    parsed.issues.append(issue("file", str(error)))
  return parsed
