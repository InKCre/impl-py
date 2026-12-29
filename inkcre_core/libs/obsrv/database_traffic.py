from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
import re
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
_TCP_INFO_OPTION = getattr(socket, "TCP_INFO", None) if sys.platform == "linux" else None
_POOL = ("runtime", "database_pool")
_SCOPE = ContextVar("database_traffic_scope", default=("runtime", "background"))
_BASELINE = "inkcre.database_traffic.baseline"
_LEASE_SCOPE = "inkcre.database_traffic.scope"


class _SocketOwner(Protocol):
  def fileno(self) -> int: ...


@dataclass
class _Reading:
  received: int | None = None
  incomplete: bool = False
  active: dict[int, tuple[_SocketOwner, int]] = field(default_factory=dict)
  functions: dict[str, tuple[int, int]] = field(default_factory=dict)

  def add(self, delta: int | None) -> None:
    if delta is None:
      self.incomplete = True
    else:
      self.received = (self.received or 0) + delta

  def snapshot(self) -> int | None:
    # Extension callbacks are serial and share an already checked-out transaction.
    total = self.received or 0
    for connection, baseline in self.active.values():
      current = record_safely(_bytes_received, connection)
      if current is None:
        self.incomplete = True
        return None
      total += max(0, current - baseline)
    return total

  def export(self, attributes: dict[str, str | int]) -> None:
    if self.incomplete or self.active:
      attributes["inkcre.database.incomplete"] = 1
    elif self.received is not None:
      attributes["inkcre.database.received_bytes"] = self.received
      if self.functions:
        ranked = sorted(self.functions.items(), key=lambda item: -item[1][1])
        attributes["inkcre.database.functions"] = ",".join(
          f"{name}={calls}/{size}" for name, (calls, size) in ranked[:8]
        )
        if len(ranked) > 8:
          attributes["inkcre.database.omitted_functions"] = len(ranked) - 8


_READINGS = ContextVar[tuple[_Reading, ...]]("database_readings", default=())


@contextmanager
def observe_database_bytes(attributes: dict[str, str | int]) -> Generator[None, None, None]:
  """Report inclusive lease traffic on an event, never as Prometheus dimensions."""
  reading = _Reading()
  token = _READINGS.set((*_READINGS.get(), reading))
  try:
    yield
  finally:
    _READINGS.reset(token)
    record_safely(reading.export, attributes)


@contextmanager
def database_function(name: str) -> Generator[None, None, None]:
  """Measure one registered callback within a serial extension program."""
  readings = _READINGS.get()
  if not readings or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", name):
    yield
    return
  reading = readings[-1]
  before = reading.snapshot()
  try:
    yield
  finally:
    after = reading.snapshot()
    if before is not None and after is not None:
      count, size = reading.functions.get(name, (0, 0))
      reading.functions[name] = (count + 1, size + max(0, after - before))


@contextmanager
def database_traffic_scope(origin: str, operation: str) -> Generator[None, None, None]:
  """Set bounded, caller-owned labels for the next database connection lease."""
  token = _SCOPE.set((origin, operation))
  parent = _READINGS.set(())
  try:
    yield
  finally:
    _READINGS.reset(parent)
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
  if _TCP_INFO_OPTION is None or counter is None or engine.dialect.driver != "psycopg":
    return
  add = partial(_add, counter)

  def checkout(_connection, entry: "ConnectionPoolEntry", _proxy) -> None:
    readings = _READINGS.get()
    connection = entry.driver_connection
    total = _bytes_received(connection)
    if total is None or connection is None:
      for reading in readings:
        reading.incomplete = True
      return
    for reading in readings:
      reading.active[id(entry)] = (connection, total)
    add(total - entry.info.get(_BASELINE, 0), _POOL)
    entry.info[_BASELINE] = total
    entry.info[_LEASE_SCOPE] = (_SCOPE.get(), readings)

  def checkin(_connection, entry: "ConnectionPoolEntry") -> None:
    lease = entry.info.pop(_LEASE_SCOPE, None)
    if lease is None:
      return
    scope, readings = lease
    total = _bytes_received(entry.driver_connection)
    delta = max(0, total - entry.info[_BASELINE]) if total is not None else None
    for reading in readings:
      reading.active.pop(id(entry))
      reading.add(delta)
    if total is not None and delta is not None:
      add(delta, scope)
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
  if _TCP_INFO_OPTION is None or counter is None:
    yield
    return
  readings = _READINGS.get()
  baseline = record_safely(_bytes_received, connection) if reuse else 0
  try:
    yield
  finally:
    total = record_safely(_bytes_received, connection)
    delta = max(0, total - baseline) if baseline is not None and total is not None else None
    for reading in readings:
      reading.add(delta)
    if delta is not None:
      _add(counter, delta, _SCOPE.get())
