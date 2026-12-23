from fractions import Fraction

from extensions.accounting.ledger import monthly_balances
from extensions.accounting.monthly import SUMMARY, Monthly, cash_legs, flows_current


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
    (split(1, "debit", "2"), 2, None, None)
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


def test_mixed_cash_lines_use_explicit_amounts_including_net_zero():
  receipt = split(1, "debit", "100", cash_flow="receipts")
  fee = split(1, "credit", "1", cash_flow="fees")
  income = split(2, "credit", "100", cash_flow="wrong-default")
  expense = split(3, "debit", "1")
  summary = Monthly({})
  summary.add({}, [receipt, fee, income, expense], {1})
  assert summary.flows == {(None, "receipts"): (100, 1), (None, "fees"): (-1, 1)}
  payment = split(4, "credit", "100", cash_flow="payments")
  assert list(cash_legs([receipt, payment], {1, 4}, transfer=False)) == [
    (receipt, 100, None, "receipts"),
    (payment, -100, None, "payments"),
  ]
  remaining = split(4, "debit", "10")
  counterpart = split(2, "credit", "110")
  assert list(cash_legs([receipt, remaining, counterpart], {1, 4}, transfer=False)) == [
    (receipt, 100, None, "receipts"),
    (counterpart, 10, 2, None),
  ]
  assert list(
    cash_legs(
      [receipt, remaining, split(2, "credit", "55"), split(3, "credit", "55")],
      {1, 4},
      transfer=False,
    )
  ) == [
    (receipt, 100, None, "receipts"),
    (remaining, 10, None, None),
  ]


def test_missing_or_changed_cash_snapshot_cannot_become_current_by_posting():
  lines = [split(1, "debit", "2"), split(2, "credit", "2")]
  original = Monthly({})
  original.add({}, lines, {1})
  assert flows_current(original.dump(), {1, 99})
  assert not flows_current(original.dump(), {2})
  legacy = {key: value for key, value in original.dump().items() if key != "cash_accounts"}
  for invalid in (legacy, original.dump()):
    assert not flows_current(invalid, {2})
    summary = Monthly(invalid)
    summary.add({}, lines, {2})
    assert not flows_current(summary.dump(), {2})
    assert summary.accounts[1]["debit"] == 4
