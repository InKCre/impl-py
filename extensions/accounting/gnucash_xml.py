"""Read GnuCash v2 records without retaining the XML tree."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
import gzip
from io import BytesIO
import re
from xml.etree.ElementTree import Element, ParseError
import zlib

from defusedxml.common import DefusedXmlException  # pyrefly: ignore [untyped-import]
from defusedxml.ElementTree import iterparse  # pyrefly: ignore [untyped-import]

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
  result = xml.findtext(tag(namespace, name))
  if result is not None and result.strip():
    return result.strip()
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
  "ROOT": "equity",
  "BANK": "asset",
  "CASH": "asset",
  "ASSET": "asset",
  "STOCK": "asset",
  "MUTUAL": "asset",
  "RECEIVABLE": "asset",
  "CREDIT": "liability",
  "LIABILITY": "liability",
  "PAYABLE": "liability",
  "EQUITY": "equity",
  "INCOME": "income",
  "EXPENSE": "expense",
  "CURRENCY": "asset",
  "TRADING": "equity",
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


class LimitedStream:
  def __init__(self, stream):
    self.stream = stream
    self.left = MAX_XML

  def read(self, size=-1) -> bytes:
    data = self.stream.read(self.left + 1 if size < 0 else min(size, self.left + 1))
    self.left -= len(data)
    if self.left < 0:
      raise ValueError("decompressed XML exceeds the size limit")
    return data


def read_account(xml: Element) -> Data:
  kind = text(xml, "act", "type")
  if kind not in ACCOUNT_TYPES:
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
    "category": ACCOUNT_TYPES[kind],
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
  for split in child(xml, "trn", "splits"):
    if split.tag != tag("trn", "split"):
      continue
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


def parse(raw: bytes) -> Parsed:
  parsed = Parsed()
  if len(raw) > MAX_UPLOAD:
    parsed.issues.append(issue("file", "compressed upload exceeds the size limit"))
    return parsed
  stack: list[Element] = []
  books = 0
  try:
    with BytesIO(raw) as payload:
      stream = gzip.GzipFile(fileobj=payload) if raw.startswith(b"\x1f\x8b") else payload
      with stream:
        for event, node in iterparse(
          LimitedStream(stream),
          events=("start", "end"),
          forbid_dtd=True,
          forbid_entities=True,
          forbid_external=True,
        ):
          if event == "start":
            stack.append(node)
            if len(stack) > MAX_DEPTH:
              raise ValueError("XML exceeds the nesting limit")
            if (
              len(stack) == 2
              and stack[0].tag == "gnc-v2"
              and node.tag == tag("gnc", "book")
            ):
              books += 1
            continue
          if len(stack) >= 3 and stack[1].tag == tag("gnc", "book"):
            is_price = (
              len(stack) == 4
              and stack[2].tag == tag("gnc", "pricedb")
              and node.tag == "price"
            )
            if len(stack) == 3 or is_price:
              try:
                read_record(parsed, node, is_price=is_price)
              except (ValueError, ZeroDivisionError) as error:
                parsed.issues.append(issue(node.tag.rsplit("}", 1)[-1], str(error)))
              stack[-2].remove(node)
          stack.pop()
    if books != 1 or not parsed.guid:
      raise ValueError("expected exactly one GnuCash XML v2 book with an ID")
  except (
    DefusedXmlException,
    ParseError,
    ValueError,
    OSError,
    EOFError,
    zlib.error,
  ) as error:
    parsed.issues.append(issue("file", str(error)))
  return parsed


def read_record(parsed: Parsed, node: Element, *, is_price: bool):
  if is_price:
    parsed.prices.append(read_price(node))
  elif node.tag == tag("book", "id"):
    parsed.guid = (node.text or "").strip()
  elif node.tag == tag("gnc", "account"):
    unique(parsed.accounts, read_account(node))
  elif node.tag == tag("gnc", "transaction"):
    unique(parsed.transactions, read_transaction(node))
  elif node.tag == tag("gnc", "commodity"):
    unit = int(text(node, "cmdty", "fraction", "100"))
    if not 1 <= unit <= 10**12:
      raise ValueError("invalid commodity fraction")
    parsed.commodities[commodity(node)] = unit
  elif node.tag.startswith("{" + URI + "gnc}"):
    name = node.tag.rsplit("}", 1)[-1]
    if name in PARTIES:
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
    elif name in UNSUPPORTED:
      parsed.unsupported[name] += 1
      if name == "GncInvoice":
        owner = node.find(tag("invoice", "owner"))
        if owner is not None:
          guid = text(node, "invoice", "guid")
          parsed.invoice_owners[guid] = text(owner, "owner", "id", "")
