"""Use the runtime URLs before handing them to the preview apps."""

import os
from pathlib import Path
import sys

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.database_contract.connection import psycopg_database_url
from app.database_contract.constants import AUTHENTICATOR_ROLE, CORE_RUNTIME_ROLE


def verify(url: str, role: str) -> None:
  with psycopg.connect(psycopg_database_url(url), connect_timeout=8) as connection:
    if connection.execute("SELECT session_user").fetchone() != (role,):
      raise ValueError("connection authenticated as an unexpected role")
    if role == AUTHENTICATOR_ROLE:
      connection.execute("SET LOCAL ROLE authenticated")
    connection.execute("SELECT id FROM inkcre.peers LIMIT 1").fetchone()


def main() -> int:
  for variable, role in (
    ("DATABASE_URL", CORE_RUNTIME_ROLE),
    ("POSTGREST_DATABASE_URL", AUTHENTICATOR_ROLE),
  ):
    try:
      verify(os.environ[variable], role)
    except psycopg.Error as error:
      reason = error.sqlstate or type(error).__name__
      if "password authentication failed" in str(error).lower():
        reason = "password authentication failed"
      print(f"Preview database login failed for {role}: {reason}", file=sys.stderr)
      return 1
    except ValueError:
      print(f"Preview database URL or role is invalid for {role}", file=sys.stderr)
      return 1
    print(f"Preview database login and read verified for {role}.")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
