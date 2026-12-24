import csv
from decimal import Decimal
from io import BytesIO, StringIO
import re

from fastapi import Response

from .graph import Data

FORMULA = re.compile(r"^\s*[=+\-@]")
UNSAFE_XML = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")
EXCEL_MIN = Decimal("2.2250738585072014e-308")
EXCEL_MAX = Decimal("9.99999999999999e307")


def excel_numeric(value: str) -> bool:
  if "/" in value:
    return False
  amount = Decimal(value)
  magnitude = amount.copy_abs()
  digits = "".join(map(str, amount.as_tuple().digits)).rstrip("0")
  return len(digits) <= 15 and (not magnitude or EXCEL_MIN <= magnitude <= EXCEL_MAX)


def export_report(report: Data, format_: str) -> Data | Response:
  if format_ == "json":
    return report
  definition = report["definition"]
  columns = ["book", "period", "definition", "version", "line", "label", "value"]
  include_balances = definition["kind"] == "trial-balance"
  if include_balances:
    columns.extend(("opening", "debit", "credit", "closing"))
  comparison = report.get("comparison")
  if comparison:
    columns.append(comparison["label"])
  if label := report.get("value_label"):
    columns[6] = label
  metadata = [
    report["book"]["name"],
    report["period"],
    definition["key"],
    definition["version"],
  ]
  values = [
    [
      *metadata,
      row["key"],
      row["label"],
      row["value"],
      *(
        [row[field] for field in ("opening", "debit", "credit", "closing")]
        if include_balances
        else []
      ),
      *([row["comparison"]] if comparison else []),
    ]
    for row in report["rows"]
  ]
  headers = {"Content-Disposition": f"attachment; filename=accounting-report.{format_}"}
  if format_ == "csv":
    stream = StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(columns)
    for row in values:
      writer.writerow(
        [
          "'" + value
          if index in {0, 1, 2, 4, 5} and isinstance(value, str) and FORMULA.match(value)
          else value
          for index, value in enumerate(row)
        ]
      )
    return Response(
      stream.getvalue().encode("utf-8-sig"), media_type="text/csv", headers=headers
    )

  from openpyxl import Workbook  # pyrefly: ignore [missing-import, untyped-import]
  from openpyxl.styles import PatternFill  # pyrefly: ignore [missing-import, untyped-import]

  workbook = Workbook()
  precision_fill = PatternFill("solid", fgColor="FFFFD879")
  text_amounts = []

  def format_amount(cell, value: str) -> None:
    if excel_numeric(value):
      # Use the exact decimal spelling as the value of a numeric XLSX cell.
      cell.data_type = "n"
    else:
      cell.fill = precision_fill
      text_amounts.append((cell.parent.title, cell.row, cell.column, value))

  sheet = workbook.active
  assert sheet is not None
  sheet.title = "报表"
  sheet.append(columns)
  for index, row in enumerate(values, 2):
    for col, value in enumerate(row, 1):
      if isinstance(value, str):
        cell = sheet.cell(index, col, UNSAFE_XML.sub("", value))
        if col >= 7:
          format_amount(cell, value)
        else:
          cell.data_type = "s"
      else:
        sheet.cell(index, col, value)
  checks = workbook.create_sheet("检查")
  checks.append(["check", "ok", "difference", "scope"])
  for index, item in enumerate(report["checks"], 2):
    difference = item["difference"]
    checks.append([item["key"], item["ok"], difference, item.get("scope", "period")])
    format_amount(checks.cell(index, 3), difference)
  if text_amounts:
    notes = workbook.create_sheet("精度说明")
    notes.append(["黄色金额以精确文本保存，Excel 求和会跳过这些单元格。"])
    notes.append(["工作表", "行号", "列号", "精确金额"])
    for title, row, col, value in text_amounts:
      notes.append([title, row, col, value])
  stream = BytesIO()
  workbook.save(stream)
  return Response(
    stream.getvalue(),
    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    headers=headers,
  )
