from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
import socket
import struct
import sys
from typing import TYPE_CHECKING, Protocol

from psycopg import Error as DriverError
from sqlalchemy import event

from .telemetry import _current_runtime, record_safely

if TYPE_CHECKING:
  from opentelemetry.metrics import Counter
  from sqlalchemy.engine import Engine
  from sqlalchemy.pool import ConnectionPoolEntry


_BYTES_RECEIVED_OFFSET = 128
_TCP_COUNTER = struct.Struct("=Q")
_TCP_INFO_SIZE = _BYTES_RECEIVED_OFFSET + _TCP_COUNTER.size
_TCP_INFO_OPTION = getattr(socket, "TCP_INFO", None)
_POOL = ("runtime", "database_pool")
_SCOPE = ContextVar("database_traffic_scope", default=("runtime", "background"))
_BASELINE = "inkcre.database_traffic.baseline"
_LEASE_SCOPE = "inkcre.database_traffic.scope"


class _SocketOwner(Protocol):
  def fileno(self) -> int: ...


@contextmanager
def database_traffic_scope(origin: str, operation: str) -> Generator[None, None, None]:
  """Set bounded, caller-owned labels for the next database connection lease."""
  token = _SCOPE.set((origin, operation))
  try:
    yield
  finally:
    _SCOPE.reset(token)


def _bytes_received(connection: _SocketOwner | None) -> int | None:
  if connection is None or _TCP_INFO_OPTION is None:
    return None
  try:
    with socket.fromfd(connection.fileno(), socket.AF_INET, socket.SOCK_STREAM) as sock:
      info = sock.getsockopt(socket.IPPROTO_TCP, _TCP_INFO_OPTION, _TCP_INFO_SIZE)
  except (DriverError, OSError, ValueError):
    return None
  if len(info) < _TCP_INFO_SIZE:
    return None
  return _TCP_COUNTER.unpack_from(info, _BYTES_RECEIVED_OFFSET)[0]


def _add(counter: "Counter", delta: int, scope: tuple[str, str]) -> None:
  if delta > 0:
    origin, operation = scope
    record_safely(counter.add, delta, {"origin": origin, "operation": operation})


def install_pool_traffic_metrics(engine: "Engine") -> None:
  runtime = _current_runtime()
  counter = runtime.database_received if runtime else None
  if sys.platform != "linux" or counter is None or engine.dialect.driver != "psycopg":
    return
  add = partial(_add, counter)

  def checkout(_connection, entry: "ConnectionPoolEntry", _proxy) -> None:
    total = _bytes_received(entry.driver_connection)
    if total is None:
      return
    add(total - entry.info.get(_BASELINE, 0), _POOL)
    entry.info[_BASELINE] = total
    entry.info[_LEASE_SCOPE] = _SCOPE.get()

  def checkin(_connection, entry: "ConnectionPoolEntry") -> None:
    scope = entry.info.pop(_LEASE_SCOPE, None)
    if scope is None:
      return
    total = _bytes_received(entry.driver_connection)
    if total is None:
      return
    add(total - entry.info[_BASELINE], scope)
    entry.info[_BASELINE] = total

  def invalidate(connection, entry: "ConnectionPoolEntry", _exception) -> None:
    checkin(connection, entry)

  event.listen(engine, "checkout", partial(record_safely, checkout))
  event.listen(engine, "checkin", partial(record_safely, checkin))
  event.listen(engine, "invalidate", partial(record_safely, invalidate))


@contextmanager
def observe_direct_connection(
  connection: _SocketOwner, *, reuse: bool = False
) -> Generator[None, None, None]:
  """Measure connection traffic while its socket is still open."""
  runtime = _current_runtime()
  counter = runtime.database_received if runtime else None
  baseline = (
    record_safely(_bytes_received, connection)
    if reuse and sys.platform == "linux" and counter
    else 0
  )
  try:
    yield
  finally:
    if sys.platform == "linux" and counter is not None:
      total = record_safely(_bytes_received, connection)
      if baseline is not None and total is not None:
        _add(counter, max(0, total - baseline), _SCOPE.get())
