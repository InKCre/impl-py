from collections.abc import Generator
from contextlib import contextmanager
from functools import partial

import psycopg

from app.database_contract.connection import psycopg_database_url
from app.database_contract.readiness import (
  ContractReadiness,
  check_database_contract,
  get_repository_heads,
)
from inkcre_core.libs.obsrv.database_traffic import observe_direct_connection


DatabaseReadiness = ContractReadiness


def check_database_readiness(
  database_url: str | None = None,
  *,
  timeout_seconds: float | None = None,
) -> ContractReadiness:
  """Check the runtime profile without importing lifecycle mutations."""
  return check_database_contract(
    profile="runtime",
    database_url=database_url,
    timeout_seconds=timeout_seconds,
  )


class ReadinessProbe:
  """Reuse one connection across serialized HTTP probes."""

  def __init__(self, database_url: str | None = None) -> None:
    self._database_url = database_url
    self._connection: psycopg.Connection | None = None

  @contextmanager
  def _connect(
    self, database_url: str | None, *, connect_timeout: int, autocommit: bool
  ) -> Generator[psycopg.Connection, None, None]:
    connection = self._connection
    reused = connection is not None and not connection.closed
    if connection is None or connection.closed:
      connection = psycopg.connect(
        psycopg_database_url(database_url),
        connect_timeout=connect_timeout,
        autocommit=autocommit,
        prepare_threshold=None,
      )
      self._connection = connection
    try:
      with observe_direct_connection(connection, reuse=reused):
        yield connection
    except BaseException:
      if not connection.broken:
        self.close()
      raise

  def check(self, timeout_seconds: float) -> ContractReadiness:
    previous = self._connection
    check = partial(
      check_database_contract,
      database_url=self._database_url,
      timeout_seconds=timeout_seconds,
      open_connection=self._connect,
    )
    result = check()
    # An idle connection may have been dropped by PostgreSQL or its proxy.
    if previous is not None and previous is self._connection and previous.broken:
      self.close()
      return check()
    return result

  def close(self) -> None:
    if self._connection is not None:
      self._connection.close()
      self._connection = None


__all__ = [
  "ContractReadiness",
  "DatabaseReadiness",
  "ReadinessProbe",
  "check_database_readiness",
  "get_repository_heads",
]
