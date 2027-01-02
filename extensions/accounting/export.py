import csv
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO, StringIO
import json
import re
from typing import Literal

from .domain import fail
from .graph import Data
from .report_rules import row_semantics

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


@dataclass(frozen=True)
class ExportFile:
  body: bytes
  media_type: str
  name: str


def scope_rows(path: str, value):
  """Keep each source reference and opening balance accessible in the workbook."""
  if isinstance(value, dict):
    for key, item in value.items():
      yield from scope_rows(f"{path}.{key}", item)
  elif isinstance(value, list):
    for index, item in enumerate(value):
      yield from scope_rows(f"{path}[{index}]", item)
  else:
    yield path, value


def export_report(report: Data, format_: Literal["csv", "xlsx"]) -> ExportFile:
  for item in report["checks"]:
    if item["key"] == "chained_reversals":
      # The amounts are known to be wrong, and a CSV file cannot say so.
      fail("transactions", item["message"], 409, problems=item["problems"])
  scope = report.get("scope") or {}
  comparison_scope = report.get("comparison_scope") or {}
  trial = scope.get("basis") == "posted_with_drafts" or "migration_trial" in (
    report.get("issue_blockers") or ()
  )
  name = f"accounting-report{'-trial' if trial else ''}.{format_}"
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
  amount_columns = set(range(7, len(columns) + 1))
  columns.extend(("role", "line_number"))
  difference_fields = [
    field
    for field in (
      "draft_difference",
      "comparison_draft_difference",
      "opening_trial_difference",
      "comparison_opening_trial_difference",
    )
    if any(field in row for row in report["rows"])
  ]
  amount_columns.update(range(len(columns) + 1, len(columns) + len(difference_fields) + 1))
  columns.extend(difference_fields)
  source = scope.get("opening_trial") or {}
  prior_year = report.get("prior_year") or {}
  export_scope = {
    "basis": scope.get("basis"),
    "balance_basis": scope.get("balance_basis"),
    "fiscal_opening_basis": scope.get("fiscal_opening_basis"),
    "first_posted_date": scope.get("first_posted_date"),
    "comparison_basis": report.get("comparison_basis"),
    "reconciliation_ok": all(item["ok"] for item in report["checks"]),
    "can_issue": report.get("can_issue"),
  }
  if "opening_voucher" in report:
    export_scope["opening_voucher"] = report["opening_voucher"]
  if adjustment := report.get("reconciliation", {}).get("opening_cash_adjustment"):
    export_scope["opening_cash_adjustment"] = adjustment
  if source:
    export_scope.update(
      opening_trial_date=source["date"],
      opening_trial_evidence=json.dumps(source["evidence"]),
    )
  if prior_year:
    export_scope.update(
      prior_year_period=prior_year["period"],
      prior_year_evidence=json.dumps(prior_year["evidence"]),
    )
  if trial:
    export_scope["issue_blockers"] = json.dumps(report.get("issue_blockers") or [])
  columns.extend(export_scope)
  metadata = [
    report["book"]["name"],
    report["period"],
    definition["key"],
    definition["version"],
  ]
  values = []
  for row in report["rows"]:
    semantics = row_semantics(definition, row["key"]) | row
    has_comparison = report.get("comparison_basis") != "missing_recorded_activity" and (
      not prior_year or row["key"] in prior_year["rows"]
    )
    values.append(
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
        *([row.get("comparison") if has_comparison else None] if comparison else []),
        semantics["role"],
        semantics.get("line_number"),
        *[
          row.get(field) if has_comparison or not field.startswith("comparison_") else None
          for field in difference_fields
        ],
        *export_scope.values(),
      ]
    )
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
    return ExportFile(stream.getvalue().encode("utf-8-sig"), "text/csv", name)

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
        if col in amount_columns:
          format_amount(cell, value)
        else:
          cell.data_type = "s"
      else:
        sheet.cell(index, col, value)
  checks = workbook.create_sheet("检查")
  checks.append(
    [
      "check",
      "ok",
      "difference",
      "scope",
      "line",
      "operator",
      "terms",
      "left_value",
      "right_value",
      "problems",
    ]
  )
  for index, item in enumerate(report["checks"], 2):
    difference = item["difference"]
    checks.append(
      [
        item["key"],
        item["ok"],
        difference,
        item.get("scope", "period"),
        item.get("line"),
        item.get("operator"),
        json.dumps(item["terms"], ensure_ascii=False) if item.get("terms") else None,
        item.get("left_value"),
        item.get("right_value"),
        json.dumps(item["problems"], ensure_ascii=False) if item.get("problems") else None,
      ]
    )
    format_amount(checks.cell(index, 3), difference)
    for field, column in (("left_value", 8), ("right_value", 9)):
      if field in item:
        format_amount(checks.cell(index, column), item[field])
  details = workbook.create_sheet("口径")
  details.append(["field", "value"])
  provenance = {
    "scope": scope,
    "comparison_scope": comparison_scope,
    "comparison": comparison,
    "comparison_basis": report.get("comparison_basis"),
    "prior_year": prior_year,
    "reconciliation_ok": export_scope["reconciliation_ok"],
    "can_issue": export_scope["can_issue"],
    "issue_blockers": report.get("issue_blockers"),
  }
  for index, (field, value) in enumerate(scope_rows("report", provenance), 2):
    cell = details.cell(index, 1, UNSAFE_XML.sub("", field))
    cell.data_type = "s"
    if isinstance(value, int) and not isinstance(value, bool):
      # Source IDs can exceed Excel's 15 significant digits.
      value = str(value)
    cell = details.cell(
      cell.row, 2, UNSAFE_XML.sub("", value) if isinstance(value, str) else value
    )
    if isinstance(value, str):
      cell.data_type = "s"
  if text_amounts:
    notes = workbook.create_sheet("精度说明")
    notes.append(["黄色金额以精确文本保存，Excel 求和会跳过这些单元格。"])
    notes.append(["工作表", "行号", "列号", "精确金额"])
    for title, row, col, value in text_amounts:
      notes.append([title, row, col, value])
  stream = BytesIO()
  workbook.save(stream)
  return ExportFile(
    stream.getvalue(),
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    name,
  )
