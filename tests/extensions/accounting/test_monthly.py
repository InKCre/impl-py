from fractions import Fraction

from extensions.accounting.ledger import monthly_balances
from extensions.accounting.monthly import SUMMARY, Monthly, cash_legs


def split(account, side, value, quantity=None, cash_flow=None):
  return {
    "account_id": account,
    "side": side,
    "base_value": value,
    "quantity": value if quantity is None else quantity,
    "cash_flow": cash_flow,
  }


def test_monthly_uses_exact_amounts_and_preserves_reversal_side():
  first = Monthly({})
  first.add({}, [split(1, "debit", "1/3", "1/7"), split(2, "credit", "1/3")], {1})
  second = Monthly({})
  second.add({}, [split(1, "debit", "-1/3", "-1/7"), split(2, "credit", "-1/3")], {1})
  periods = [
    {"start": "2026-01-01", SUMMARY: first.dump()},
    {"start": "2026-02-01", SUMMARY: second.dump()},
  ]
  balances = monthly_balances(periods, "2026-02-01", "base_value")
  assert balances[1].opening == Fraction(1, 3)
  assert balances[1].debit == Fraction(-1, 3)
  assert balances[1].credit == balances[1].closing == 0
  assert balances[2].income_credit == Fraction(-1, 3)
  quantities = monthly_balances(periods, "2026-02-01", "quantity")
  assert quantities[1].opening == Fraction(1, 7) and quantities[1].closing == 0


def test_monthly_cash_uses_latest_account_default_and_retains_unclassified_activity():
  summary = Monthly({})
  line = split(2, "credit", "2")
  summary.add({}, [split(1, "debit", "2"), line], {1})
  summary.add({}, [split(1, "debit", "-2"), split(2, "credit", "-2")], {1})
  summary = Monthly(summary.dump())
  assert summary.flows == {(2, None): (0, 2)}
  assert list(cash_legs([split(1, "debit", "2"), line], {1}, transfer=True)) == [
    (split(1, "debit", "2"), 2, False)
  ]


def test_monthly_profit_transfer_and_its_reversal_only_affect_balance():
  summary = Monthly({})
  for doc, amount in (
    ({"kind": "profit_transfer"}, "7"),
    ({"kind": "reversal", "original_kind": "profit_transfer"}, "-3"),
  ):
    summary.add(doc, [split(1, "debit", amount), split(2, "credit", amount)], set())
  balances = monthly_balances(
    [{"start": "2026-12-01", SUMMARY: summary.dump()}], "2026-12-01", "base_value"
  )
  assert balances[1].debit == 4 and balances[2].credit == 4
  assert balances[1].income_debit == balances[2].income_credit == 0
