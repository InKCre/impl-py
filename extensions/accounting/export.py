import csv
from io import BytesIO, StringIO
import re

from fastapi import Response

from .graph import Data

FORMULA = re.compile(r"^\s*[=+\-@]")
UNSAFE_XML = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")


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
    return Response(stream.getvalue(), media_type="text/csv", headers=headers)

  from openpyxl import Workbook  # pyrefly: ignore [missing-import, untyped-import]

  workbook = Workbook()
  sheet = workbook.active
  assert sheet is not None
  sheet.title = "报表"
  sheet.append(columns)
  for index, row in enumerate(values, 2):
    for col, value in enumerate(row, 1):
      # Exact amount strings survive Excel's numeric precision limit.
      if isinstance(value, str):
        cell = sheet.cell(index, col, UNSAFE_XML.sub("", value))
        cell.data_type = "s"
      else:
        sheet.cell(index, col, value)
  checks = workbook.create_sheet("检查")
  checks.append(["check", "ok", "difference", "scope"])
  for item in report["checks"]:
    checks.append(
      [item["key"], item["ok"], item["difference"], item.get("scope", "period")]
    )
  stream = BytesIO()
  workbook.save(stream)
  return Response(
    stream.getvalue(),
    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    headers=headers,
  )
