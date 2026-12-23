from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

from fastapi import Response
from openpyxl import load_workbook  # pyrefly: ignore [missing-import, untyped-import]

from extensions.accounting.export import export_report


def sample():
  return {
    "book": {"name": "中文账簿"},
    "period": "2026-01",
    "definition": {"kind": "trial-balance", "key": "trial", "version": 1},
    "comparison": {"label": "上期"},
    "rows": [
      {
        "key": "0001",
        "label": "=中文公式",
        "value": "1234567890123.45",
        "opening": "12345678901234500",
        "debit": "1/3",
        "credit": "123456789012345.6",
        "closing": "-12.25",
        "comparison": "0",
      }
    ],
    "checks": [{"key": "balance", "ok": False, "difference": "-1/7"}],
  }


def test_xlsx_preserves_exact_fallback_and_uses_numeric_excel_cells():
  response = export_report(sample(), "xlsx")
  assert isinstance(response, Response)
  workbook = load_workbook(BytesIO(bytes(response.body)))
  try:
    cells = list(workbook["报表"].rows)[1]
    assert cells[4].value == "0001" and cells[4].data_type == "s"
    assert cells[5].value == "=中文公式" and cells[5].data_type == "s"
    for index, expected in (
      (6, "1234567890123.45"),
      (7, "12345678901234500"),
      (10, "-12.25"),
      (11, "0"),
    ):
      assert cells[index].data_type == "n"
      assert Decimal(str(cells[index].value)) == Decimal(expected)
    for index, expected in ((8, "1/3"), (9, "123456789012345.6")):
      assert cells[index].data_type == "s" and cells[index].value == expected
      assert cells[index].fill.patternType == "solid"
    assert workbook["检查"]["C2"].value == "-1/7"
    assert ("报表", 2, 9, "1/3") in list(workbook["精度说明"].values)
  finally:
    workbook.close()


def test_csv_includes_excel_utf8_bom_and_neutralizes_formulas():
  response = export_report(sample(), "csv")
  assert isinstance(response, Response)
  raw = bytes(response.body)
  assert raw.startswith(b"\xef\xbb\xbf")
  assert "中文账簿,2026-01,trial,1,0001,'=中文公式" in raw.decode("utf-8-sig")


def test_xlsx_numeric_xml_uses_the_exact_decimal_spelling():
  report = sample()
  amount = format(Decimal("7.49544228952945E-288"), "f")
  report["rows"][0]["value"] = amount
  response = export_report(report, "xlsx")
  assert isinstance(response, Response)
  with ZipFile(BytesIO(bytes(response.body))) as archive:
    sheet = ElementTree.fromstring(archive.read("xl/worksheets/sheet1.xml"))
  cell = sheet.find(".//{*}c[@r='G2']")
  assert cell is not None and cell.get("t") == "n"
  assert cell.findtext("{*}v") == amount
