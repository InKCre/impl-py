"""Independent GnuCash XML v2 balance oracle (Python standard library only)."""

import argparse
from collections import defaultdict
from collections.abc import Iterator
from typing import Protocol
from datetime import date
from fractions import Fraction
import gzip
import json
from pathlib import Path
import re
from xml.etree.ElementTree import Element, TreeBuilder
from xml.parsers import expat


class XMLStream(Protocol):
  def read(self, size: int, /) -> bytes: ...


def tag(prefix: str, name: str) -> str:
  return f"http://www.gnucash.org/XML/{prefix}}}{name}"


BOOK = ("gnc-v2", tag("gnc", "book"))


def records(stream: XMLStream, max_bytes: int) -> Iterator[Element]:
  """Read one direct account/transaction subtree at a time, with DTDs forbidden."""
  parser = expat.ParserCreate(namespace_separator="}")
  stack: list[str] = []
  ready: list[Element] = []
  builder: TreeBuilder | None = None
  book_count = 0

  def reject_dtd(*_):
    raise ValueError("DTD declarations are forbidden")

  def start(name, attrs):
    nonlocal builder, book_count
    stack.append(name)
    if tuple(stack) == BOOK:
      book_count += 1
    if (
      len(stack) == 3
      and tuple(stack[:2]) == BOOK
      and name in (tag("gnc", "account"), tag("gnc", "transaction"))
    ):
      builder = TreeBuilder()
    if builder is not None:
      builder.start(name, attrs)

  def end(name):
    nonlocal builder
    if builder is not None:
      builder.end(name)
      if len(stack) == 3:
        ready.append(builder.close())
        builder = None
    stack.pop()

  def characters(data):
    if builder is not None:
      builder.data(data)

  parser.StartDoctypeDeclHandler = reject_dtd
  parser.StartElementHandler = start
  parser.EndElementHandler = end
  parser.CharacterDataHandler = characters
  remaining = max_bytes
  while data := stream.read(min(65536, remaining + 1)):
    remaining -= len(data)
    if remaining < 0:
      raise ValueError("XML exceeds the decompressed size limit")
    parser.Parse(data, False)
    yield from ready
    ready.clear()
  parser.Parse(b"", True)
  if book_count != 1:
    raise ValueError("expected one GnuCash XML v2 book")


def required(element: Element, *path: str) -> str:
  # Namespace URIs contain slashes. Match direct children without XPath.
  for name in path:
    child = next((item for item in element if item.tag == name), None)
    if child is None:
      raise ValueError(f"missing {name}")
    element = child
  if not element.text or not element.text.strip():
    raise ValueError(f"empty {path[-1]}")
  return element.text.strip()


def transaction_slots(record: Element) -> dict[str, Element]:
  slots = next((child for child in record if child.tag == tag("trn", "slots")), ())
  return {
    required(slot, tag("slot", "key")): value
    for slot in slots
    for value in slot
    if value.tag == tag("slot", "value")
  }


def gnc_number(text: str) -> Fraction:
  if not re.fullmatch(r"-?[0-9]+/-?[0-9]+", text):
    raise ValueError(f"invalid GnuCash number: {text!r}")
  numerator, denominator = map(int, text.split("/"))
  if denominator < 0:  # Legacy GnuCash multiplication convention.
    return Fraction(numerator * -denominator)
  return Fraction(numerator, denominator)


def summarize(stream: XMLStream, cutoffs: list[date], max_bytes: int) -> dict:
  accounts: dict[str, str] = {}
  referenced: set[str] = set()
  quantities: dict[tuple[date, str], Fraction] = defaultdict(Fraction)
  values: dict[tuple[date, str, str, str], Fraction] = defaultdict(Fraction)
  transactions = set()
  voided = 0
  for record in records(stream, max_bytes):
    if record.tag == tag("gnc", "account"):
      guid = required(record, tag("act", "id"))
      if guid in accounts:
        raise ValueError(f"duplicate account {guid}")
      accounts[guid] = required(record, tag("act", "name"))
      continue

    guid = required(record, tag("trn", "id"))
    if guid in transactions:
      raise ValueError(f"duplicate transaction {guid}")
    transactions.add(guid)
    splits = next((child for child in record if child.tag == tag("trn", "splits")), None)
    if splits is None or not len(splits):
      raise ValueError(f"transaction has no splits: {guid}")
    slots = transaction_slots(record)
    if "void-time" in slots or any(
      required(split, tag("split", "reconciled-state")) == "v" for split in splits
    ):
      voided += 1
      continue
    posted = date.fromisoformat(
      required(record, tag("trn", "date-posted"), tag("ts", "date"))[:10]
    )
    space = required(record, tag("trn", "currency"), tag("cmdty", "space"))
    currency = required(record, tag("trn", "currency"), tag("cmdty", "id"))
    transaction_total = Fraction()
    for split in splits:
      account = required(split, tag("split", "account"))
      referenced.add(account)
      quantity = gnc_number(required(split, tag("split", "quantity")))
      value = gnc_number(required(split, tag("split", "value")))
      quantities[posted, account] += quantity
      values[posted, account, space, currency] += value
      transaction_total += value
    if transaction_total:
      raise ValueError(f"unbalanced transaction {guid}: {transaction_total}")

  missing = referenced - accounts.keys()
  if missing:
    raise ValueError(f"unknown account GUIDs: {', '.join(sorted(missing))}")
  if not cutoffs and quantities:
    cutoffs = [max(posted for posted, _ in quantities)]

  snapshots = {}
  for cutoff in sorted(set(cutoffs)):
    quantity_totals = dict.fromkeys(accounts, Fraction())
    value_totals: dict[tuple[str, str, str], Fraction] = defaultdict(Fraction)
    for (posted, account), quantity in quantities.items():
      if posted <= cutoff:
        quantity_totals[account] += quantity
    for (posted, account, space, currency), value in values.items():
      if posted <= cutoff:
        value_totals[account, space, currency] += value
    snapshots[cutoff.isoformat()] = {
      "quantity_by_account": {
        account: str(quantity) for account, quantity in quantity_totals.items()
      },
      "value_by_account_and_currency": [
        [account, space, currency, str(value)]
        for (account, space, currency), value in sorted(value_totals.items())
      ],
    }
  return {
    "accounts": accounts,
    "transactions": len(transactions),
    "voided": voided,
    "balances": snapshots,
  }


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("book", type=Path)
  parser.add_argument("--as-of", action="append", type=date.fromisoformat, default=[])
  parser.add_argument("--max-xml-bytes", type=int, default=128 * 1024 * 1024)
  args = parser.parse_args()
  if args.max_xml_bytes <= 0:
    parser.error("--max-xml-bytes must be positive")
  try:
    with args.book.open("rb") as raw:
      compressed = raw.peek(2).startswith(b"\x1f\x8b")
      if compressed:
        with gzip.GzipFile(fileobj=raw) as xml:
          result = summarize(xml, args.as_of, args.max_xml_bytes)
      else:
        result = summarize(raw, args.as_of, args.max_xml_bytes)
  except (OSError, EOFError, ValueError, ZeroDivisionError, expat.ExpatError) as error:
    parser.exit(1, f"{error}\n")
  print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
  main()
