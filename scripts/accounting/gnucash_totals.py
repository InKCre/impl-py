"""Independent GnuCash XML v2 balance oracle (Python standard library only)."""

from __future__ import annotations

import argparse
from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterator
from datetime import date
from fractions import Fraction
from functools import cache
import gzip
import json
from pathlib import Path
import re
from typing import Protocol
from xml.etree.ElementTree import Element, ParseError, TreeBuilder, XMLParser
import zlib


class XMLStream(Protocol):
  def read(self, size: int, /) -> bytes: ...


MAX_XML = 128 * 1024 * 1024
DailyBalances = dict[tuple[str, str, str], tuple[Fraction, Fraction]]


@cache
def tag(path: str) -> str:
  """Expand code-defined paths, irrespective of the prefixes in the source file."""
  return re.sub(r"(\w+):", r"{http://www.gnucash.org/XML/\1}", path)


BOOK = ["gnc-v2", tag("gnc:book")]
ACCOUNT = tag("gnc:account")
TRANSACTION = tag("gnc:transaction")
DATE = tag("ts:date")


class _Records:
  """Keep direct account/transaction subtrees and dates, including those in price lists."""

  def __init__(self):
    self.path: list[str] = []
    self.books = 0
    self.ready: list[Element] = []
    self.tree: TreeBuilder | None = None
    self.depth = 0

  def doctype(self, name, pubid, system):
    raise ValueError("DTD declarations are forbidden")

  def start(self, name: str, attrs: dict[str, str]):
    if self.tree is None and (
      name == DATE or (self.path == BOOK and name in (ACCOUNT, TRANSACTION))
    ):
      self.depth = len(self.path)
      self.tree = TreeBuilder()
    self.path.append(name)
    if self.path == BOOK:
      self.books += 1
    if self.tree is not None:
      self.tree.start(name, attrs)

  def data(self, text: str):
    if self.tree is not None:
      self.tree.data(text)

  def end(self, name: str):
    self.path.pop()
    if self.tree is not None:
      self.tree.end(name)
      if len(self.path) == self.depth:
        self.ready.append(self.tree.close())
        self.tree = None


def records(stream: XMLStream, max_bytes: int) -> Iterator[Element]:
  target = _Records()
  parser = XMLParser(target=target)
  while data := stream.read(min(65536, max_bytes + 1)):
    max_bytes -= len(data)
    if max_bytes < 0:
      raise ValueError("XML exceeds the decompressed size limit")
    parser.feed(data)
    yield from target.ready
    target.ready.clear()
  parser.close()
  # Expat may defer the final records when one token spans several buffers.
  yield from target.ready
  if target.books != 1:
    raise ValueError("expected one GnuCash XML v2 book")


def required(element: Element, path: str) -> str:
  value = element.findtext(tag(path))
  if value is None or not value.strip():
    raise ValueError(f"missing {path}")
  return value.strip()


def gnc_number(text: str) -> Fraction:
  if not re.fullmatch(r"[+-]?[0-9]+/[+-]?[0-9]+", text):
    raise ValueError(f"invalid GnuCash number: {text!r}")
  numerator, denominator = map(int, text.split("/"))
  if denominator == 0:
    raise ValueError(f"zero denominator: {text!r}")
  if denominator < 0:  # Legacy GnuCash multiplication convention.
    return Fraction(numerator * -denominator)
  return Fraction(numerator, denominator)


def summarize(
  stream: XMLStream, cutoffs: list[date] | None, max_bytes: int = MAX_XML
) -> dict:
  """With cutoffs=None, check every month mentioned in the source book."""
  months: set[str] = set()
  accounts: dict[str, str] = {}
  journal: dict[date, DailyBalances] = defaultdict(dict)
  zero = Fraction(), Fraction()
  referenced: set[str] = set()
  transactions = set()
  voided = 0
  for record in records(stream, max_bytes):
    if cutoffs is None:
      for node in record.iter(DATE):
        if stamp := (node.text or "").strip():
          months.add(stamp[:7])
    if record.tag == DATE:
      continue
    if record.tag == ACCOUNT:
      guid = required(record, "act:id")
      if guid in accounts:
        raise ValueError(f"duplicate account {guid}")
      accounts[guid] = required(record, "act:name")
      continue

    guid = required(record, "trn:id")
    if guid in transactions:
      raise ValueError(f"duplicate transaction {guid}")
    transactions.add(guid)
    splits = record.find(tag("trn:splits"))
    if splits is None or not len(splits):
      raise ValueError(f"transaction has no splits: {guid}")
    keys = {
      required(slot, "slot:key")
      for slot in record.findall(tag("trn:slots/*"))
      if slot.find(tag("slot:value")) is not None
    }
    if "void-time" in keys or any(
      required(split, "split:reconciled-state") == "v" for split in splits
    ):
      voided += 1
      continue
    posted = date.fromisoformat(required(record, "trn:date-posted/ts:date")[:10])
    space = required(record, "trn:currency/cmdty:space")
    currency = required(record, "trn:currency/cmdty:id")
    transaction_total = Fraction()
    for split in splits:
      account = required(split, "split:account")
      quantity = gnc_number(required(split, "split:quantity"))
      value = gnc_number(required(split, "split:value"))
      key = account, space, currency
      units, amount = journal[posted].get(key, zero)
      journal[posted][key] = (units + quantity, amount + value)
      referenced.add(account)
      transaction_total += value
    if transaction_total:
      raise ValueError(f"unbalanced transaction {guid}: {transaction_total}")

  missing = referenced - accounts.keys()
  if missing:
    raise ValueError(f"unknown account GUIDs: {', '.join(sorted(missing))}")
  if cutoffs is None:
    cutoffs = []
    for month in months:
      year, number = map(int, month.split("-"))
      cutoffs.append(date(year, number, monthrange(year, number)[1]))
  if not cutoffs and journal:
    cutoffs = [max(journal)]

  snapshots = {}
  days = sorted(journal, reverse=True)
  quantity_totals = dict.fromkeys(accounts, Fraction())
  value_totals: dict[tuple[str, str, str], Fraction] = defaultdict(Fraction)
  for cutoff in sorted(set(cutoffs)):
    while days and days[-1] <= cutoff:
      day = days.pop()
      movements = journal.pop(day)
      for (account, space, currency), (quantity, value) in movements.items():
        quantity_totals[account] += quantity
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
  parser.add_argument(
    "--as-of",
    action="append",
    type=date.fromisoformat,
    default=[],
    metavar="YYYY-MM-DD",
    help="Inclusive. Repeat for several dates. Defaults to last non-void posting.",
  )
  parser.add_argument("--max-xml-bytes", type=int, default=MAX_XML)
  args = parser.parse_args()
  if args.max_xml_bytes <= 0:
    parser.error("--max-xml-bytes must be positive")
  try:
    with args.book.open("rb") as raw:
      compressed = raw.peek(2).startswith(b"\x1f\x8b")
      with gzip.GzipFile(fileobj=raw) if compressed else raw as xml:
        result = summarize(xml, args.as_of, args.max_xml_bytes)
  except (OSError, EOFError, ValueError, ParseError, LookupError, zlib.error) as error:
    parser.exit(1, f"{args.book.name}: {error}\n")
  print(json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
  main()
