"""Observe the application engine, including transaction boundaries."""

from contextlib import contextmanager
from collections.abc import Generator

from sqlalchemy import event

from app.engine import ASYNC_DB_ENGINE


@contextmanager
def record_sql() -> Generator[list[tuple[str, set[str]]], None, None]:
  statements = []
  engine = ASYNC_DB_ENGINE.sync_engine

  def execute(conn, cursor, sql, parameters, context, executemany):  # noqa: PLR0913
    dates = {
      value
      for row in ((parameters,) if isinstance(parameters, dict) else parameters)
      for value in row.values()
      if isinstance(value, str) and len(value) == 10 and value[4] == value[7] == "-"
    }
    statements.append((sql, dates))

  def begin(conn):
    statements.append(("BEGIN", set()))

  def commit(conn):
    statements.append(("COMMIT", set()))

  listeners = {"before_cursor_execute": execute, "begin": begin, "commit": commit}
  for name, listener in listeners.items():
    event.listen(engine, name, listener)
  try:
    yield statements
  finally:
    for name, listener in listeners.items():
      event.remove(engine, name, listener)
