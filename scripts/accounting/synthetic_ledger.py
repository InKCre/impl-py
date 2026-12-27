"""Write a deterministic synthetic ledger graph as newline-delimited JSON."""

import argparse
from calendar import monthrange
from collections.abc import Iterator
from datetime import date
import json
import sys
from typing import Literal


type Block = tuple[Literal["block"], int, str, dict[str, object]]
type Edge = tuple[Literal["relation"], int, int, str]
type Row = Block | Edge


def ledger(postings: int, accounts: int, dimensions: int) -> Iterator[Row]:
  if postings < 2 or postings % 2:
    raise ValueError("postings must be a positive multiple of two")
  if accounts < 2 or dimensions < 0:
    raise ValueError("at least two accounts and a nonnegative dimension count required")

  book, commodity = 1, 2
  yield (
    "block",
    book,
    "book",
    {"name": "Synthetic ledger", "base_currency": "CNY", "fiscal_year_start": 1},
  )
  yield (
    "block",
    commodity,
    "commodity",
    {"namespace": "ISO4217", "code": "CNY", "fraction": 100},
  )
  for month in range(1, 13):
    period = month + 2
    yield (
      "block",
      period,
      "period",
      {
        "start_date": date(2026, month, 1).isoformat(),
        "end_date": date(2026, month, monthrange(2026, month)[1]).isoformat(),
        "state": "open",
      },
    )
    yield "relation", period, book, "book"
  first_account = 15
  for index in range(accounts):
    account = first_account + index
    yield (
      "block",
      account,
      "account",
      {
        "code": str(1000 + index),
        "name": f"Account {index + 1}",
        "category": "asset" if index % 2 == 0 else "equity",
        "postable": True,
        "active": True,
      },
    )
    yield "relation", account, book, "book"
    yield "relation", account, commodity, "commodity"

  first_party = first_account + accounts
  for index in range(dimensions):
    yield "block", first_party + index, "party", {"name": f"Party {index + 1}"}

  first_transaction = first_party + dimensions
  for index in range(postings // 2):
    transaction = first_transaction + 3 * index
    posted = date(2026, 1 + index % 12, 1 + (index // 12) % 28)
    yield (
      "block",
      transaction,
      "transaction",
      {
        "date": posted.isoformat(),
        "number": str(index // 12 + 1),
        "description": f"Synthetic voucher {index + 1}",
        "state": "posted",
        "kind": "normal",
        "currency": "CNY",
        "exchange_rate": "1",
      },
    )
    yield "relation", transaction, book, "book"
    debit = index % accounts
    cents = 100 + index % 9900
    amount = f"{cents // 100}.{cents % 100:02d}"
    for line, side in enumerate(("debit", "credit"), 1):
      posting = transaction + line
      account = first_account + (debit + line - 1) % accounts
      yield (
        "block",
        posting,
        "posting",
        {
          "side": side,
          "value": amount,
          "quantity": amount,
          "base_value": amount,
          "line": line,
        },
      )
      yield "relation", transaction, posting, "posting"
      yield "relation", posting, account, "account"
      if dimensions:
        yield "relation", posting, first_party + index % dimensions, "dimension"


def lines(postings: int, accounts: int, dimensions: int) -> Iterator[str]:
  for row in ledger(postings, accounts, dimensions):
    if row[0] == "block":
      row = (*row[:2], f"extensions.accounting.{row[2]}.v1", row[3])
    yield json.dumps(row, separators=(",", ":")) + "\n"


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--postings", type=int, default=100_000)
  parser.add_argument("--accounts", type=int, default=100)
  parser.add_argument("--dimensions", type=int, default=20)
  args = parser.parse_args()
  try:
    sys.stdout.writelines(lines(args.postings, args.accounts, args.dimensions))
  except ValueError as error:
    parser.error(str(error))


if __name__ == "__main__":
  main()
