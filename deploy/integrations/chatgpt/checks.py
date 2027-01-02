"""Shared upgrade checks and read-only probes for the candidate Python App."""

CONTRACT = {
  "database": "ok",
  "migration": "ok",
  "roles": "ok",
  "privileges": "ok",
  "catalog": "ok",
  "seed": "not_required",
}
RUNTIME_LOGIN = """
from app.database_contract.connection import database_connection
from app.database_contract.constants import CORE_RUNTIME_ROLE

with database_connection() as connection, connection.cursor() as cursor:
  cursor.execute("SET TRANSACTION READ ONLY")
  cursor.execute("SELECT current_user")
  print("ok" if cursor.fetchone()[0] == CORE_RUNTIME_ROLE else "wrong role")
"""
ACTIVE_JOBS = """
import sys
from app.database_contract.connection import database_connection
from app.database_contract.constants import PROTOCOL_SCHEMA
from psycopg import sql

with database_connection() as connection, connection.cursor() as cursor:
  cursor.execute("SET TRANSACTION READ ONLY")
  cursor.execute("SET LOCAL statement_timeout = '10s'")
  hold = "--hold-admission" in sys.argv
  if hold:
    cursor.execute(
      "SELECT pg_try_advisory_xact_lock(hashtextextended('inkcre.job.admission', 0))"
    )
    if not cursor.fetchone()[0]:
      raise SystemExit("Job admission is busy")
  cursor.execute(sql.SQL(
    "SELECT EXISTS (SELECT 1 FROM {}.jobs WHERE status IN ('pending', 'running'))"
  ).format(sql.Identifier(PROTOCOL_SCHEMA)))
  print("active" if cursor.fetchone()[0] else "idle", flush=True)
  if hold:
    sys.stdin.read()
"""


class UpgradeError(Exception):
  pass


def require(condition, message):
  if not condition:
    raise UpgradeError(message)


def contract_status(report):
  return {
    name: component["status"]
    for name, component in report.items()
    if isinstance(component, dict) and "status" in component
  }
