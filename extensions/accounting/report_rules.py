"""Statement row identities and the Ministry of Finance's small-enterprise checks."""

from dataclasses import dataclass
from fractions import Fraction

from .domain import exact
from .graph import Data


def check(key: str, difference: Fraction | int, **details) -> Data:
  issues = any(
    details.get(field) for field in ("problems", "duplicate_codes", "unclassified_count")
  )
  return {
    "key": key,
    "ok": not difference and not issues,
    "difference": exact(Fraction(difference)),
    **details,
  }


@dataclass(frozen=True)
class Relation:
  line: int
  add: tuple[int, ...]
  subtract: tuple[int, ...] = ()
  includes: bool = False


# 财会〔2011〕17 号附录，资产负债表第 74–75 页、利润表第 78 页、
# 现金流量表第 82 页。独立于可修改的账簿公式，校验实际生成的报表行。
STATUTORY_RELATIONS = {
  "balance-sheet": (
    Relation(15, (1, 2, 3, 4, 5, 6, 7, 8, 9, 14)),
    Relation(9, (10, 11, 12, 13), includes=True),
    Relation(29, (16, 17, 20, 21, 22, 23, 24, 25, 26, 27, 28)),
    Relation(20, (18,), (19,)),
    Relation(30, (15, 29)),
    Relation(41, (31, 32, 33, 34, 35, 36, 37, 38, 39, 40)),
    Relation(46, (42, 43, 44, 45)),
    Relation(47, (41, 46)),
    Relation(52, (48, 49, 50, 51)),
    Relation(53, (47, 52)),
    Relation(53, (30,)),
  ),
  "income-statement": (
    Relation(21, (1, 20), (2, 3, 11, 14, 18)),
    Relation(3, (4, 5, 6, 7, 8, 9, 10), includes=True),
    Relation(11, (12, 13), includes=True),
    Relation(14, (15, 16, 17), includes=True),
    Relation(18, (19,), includes=True),
    Relation(30, (21, 22), (24,)),
    Relation(22, (23,), includes=True),
    Relation(24, (25, 26, 27, 28, 29), includes=True),
    Relation(32, (30,), (31,)),
  ),
  "cash-flow": (
    Relation(7, (1, 2), (3, 4, 5, 6)),
    Relation(13, (8, 9, 10), (11, 12)),
    Relation(19, (14, 15), (16, 17, 18)),
    Relation(20, (7, 13, 19)),
    Relation(22, (20, 21)),
  ),
}


def official_line_numbers(definition: Data) -> frozenset[str]:
  """Use saved template provenance, including charts installed before these checks."""
  if (definition.get("origin") or {}).get("template") != "small-enterprise-cn":
    return frozenset()
  return frozenset(
    str(line)
    for relation in STATUTORY_RELATIONS.get(definition["kind"], ())
    for line in (relation.line, *relation.add, *relation.subtract)
  )


def row_semantics(definition: Data, key: str) -> Data:
  official = official_line_numbers(definition)
  if key in official:
    return {"line_number": int(key), "role": "statement"}
  if definition["kind"] == "trial-balance":
    return {"role": "account"}
  if definition["kind"] == "cash-flow" and key in {"unclassified", "__unclassified__"}:
    return {"role": "diagnostic"}
  if (
    official
    and definition["kind"] == "balance-sheet"
    and key in {"retained-posted", "earnings"}
  ):
    return {"role": "calculation"}
  return {"role": "statement"}


def statutory_checks(definition: Data, values: dict[str, Fraction]) -> list[Data]:
  if not official_line_numbers(definition):
    return []
  checks = []
  for relation in STATUTORY_RELATIONS[definition["kind"]]:
    left = str(relation.line)
    terms = {
      **{str(line): 1 for line in relation.add},
      **{str(line): -1 for line in relation.subtract},
    }
    operator = ">=" if relation.includes else "="
    name = "includes" if relation.includes else "equals"
    key = f"small_enterprise_line_{left}_{name}_{relation.add[0]}"
    location = {"line": left, "operator": operator, "terms": terms}
    if missing := ({left, *terms} - values.keys()):
      checks.append(
        check(key, 0, **location, problems=[{"missing_rows": sorted(missing, key=int)}])
      )
      continue
    lhs = values[left]
    rhs = sum((sign * values[row] for row, sign in terms.items()), Fraction())
    difference = lhs - rhs
    if relation.includes:
      difference = min(difference, Fraction())
    checks.append(
      check(key, difference, **location, left_value=exact(lhs), right_value=exact(rhs))
    )
  return checks
