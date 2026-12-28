from datetime import date
import gzip
from io import BytesIO
import json
import sys

import pytest

from scripts.accounting.gnucash_totals import main, summarize


def _split(account: str, quantity: str, value: str, state: str = "n") -> str:
  return f"""<trn:split>
    <split:account>{account}</split:account>
    <split:quantity>{quantity}</split:quantity>
    <split:value>{value}</split:value>
    <split:reconciled-state>{state}</split:reconciled-state>
  </trn:split>"""


def _transaction(identity: str, month: str, splits: str) -> str:
  return f"""<gnc:transaction><trn:id>{identity}</trn:id>
    <trn:date-posted><ts:date>2026-{month}-10 11:00:00 +0800</ts:date></trn:date-posted>
    <trn:currency><cmdty:space>ISO4217</cmdty:space><cmdty:id>USD</cmdty:id></trn:currency>
    <trn:splits>{splits}</trn:splits>
  </gnc:transaction>"""


def _book() -> bytes:
  namespaces = " ".join(
    f'xmlns:{prefix}="http://www.gnucash.org/XML/{prefix}"'
    for prefix in ("gnc", "act", "trn", "ts", "cmdty", "split", "slot")
  )
  jan = _transaction("jan", "01", _split("a", "1/3", "1/7") + _split("b", "-1/7", "-1/7"))
  feb = _transaction("feb", "02", _split("a", "2/-3", "3/7") + _split("b", "-3/7", "-3/7"))
  void = _transaction("void", "02", _split("a", "20/1", "20/1", "v"))
  return f"""<gnc-v2 {namespaces}><gnc:book version="2.0.0">
    <gnc:account><act:id>a</act:id><act:name>Units</act:name></gnc:account>
    <gnc:account><act:id>b</act:id><act:name>Cash</act:name></gnc:account>
    {feb}{jan}{void}
    <gnc:transaction><trn:id>void-slot</trn:id>
      <trn:slots><slot><slot:key>void-time</slot:key>
        <slot:value type="string">2026-02-12 11:00:00 +0800</slot:value>
      </slot></trn:slots>
      <trn:splits>{_split("a", "90/1", "90/1")}</trn:splits>
    </gnc:transaction>
    <gnc:template-transactions>
      {_transaction("template", "01", _split("missing", "4/1", "4/1"))}
    </gnc:template-transactions>
  </gnc:book></gnc-v2>""".encode()


def test_exact_snapshots_for_plain_and_gzip(tmp_path, monkeypatch, capsys):
  # Expat can defer input following a large token until the parser closes.
  xml = b"<!--" + b"x" * (192 * 1024) + b"-->" + _book()
  arguments = ["--as-of", "2026-01-31", "--as-of", "2026-02-28"]
  plain = tmp_path / "plain"
  compressed = tmp_path / "compressed"
  plain.write_bytes(xml)
  compressed.write_bytes(gzip.compress(xml))
  for file in (plain, compressed):
    monkeypatch.setattr(sys, "argv", ["gnucash_totals.py", str(file), *arguments])
    main()
    result = json.loads(capsys.readouterr().out)
    assert (result["transactions"], result["voided"]) == (4, 2)
    assert result["balances"] == {
      "2026-01-31": {
        "quantity_by_account": {"a": "1/3", "b": "-1/7"},
        "value_by_account_and_currency": [
          ["a", "ISO4217", "USD", "1/7"],
          ["b", "ISO4217", "USD", "-1/7"],
        ],
      },
      "2026-02-28": {
        "quantity_by_account": {"a": "19/3", "b": "-4/7"},
        "value_by_account_and_currency": [
          ["a", "ISO4217", "USD", "4/7"],
          ["b", "ISO4217", "USD", "-4/7"],
        ],
      },
    }


@pytest.mark.parametrize(
  ("xml", "size", "message"),
  [
    (b'<!DOCTYPE gnc-v2 [<!ENTITY duplicate "value">]>' + _book(), 65536, "DTD"),
    (_book(), 50, "size limit"),
    (_book().replace(b"<act:id>b", b"<act:id>c"), 65536, "unknown account GUIDs"),
    (_book().replace(b"<split:value>-3/7", b"<split:value>-2/7"), 65536, "unbalanced"),
  ],
  ids=["dtd", "size-limit", "unknown-account", "unbalanced"],
)
def test_refuses_incomplete_or_unsafe_totals(xml, size, message):
  with pytest.raises(ValueError, match=message):
    summarize(BytesIO(xml), [date(2026, 2, 28)], size)
