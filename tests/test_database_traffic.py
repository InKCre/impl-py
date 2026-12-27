"""Use the kernel's actual per-socket counter and a reused PostgreSQL connection."""

from collections import Counter
import socket
import sys

import pytest
from psycopg import OperationalError
from sqlalchemy import text

from app.settings import settings
from inkcre_core import Core, current_core
from inkcre_core.libs.obsrv import database_traffic
from inkcre_core.libs.obsrv.database_traffic import (
  _bytes_received,
  database_traffic_scope,
  install_pool_traffic_metrics,
)
from inkcre_core.libs.obsrv.telemetry import _Runtime


requires_tcp_info = pytest.mark.skipif(sys.platform != "linux", reason="Linux TCP_INFO")


@requires_tcp_info
def test_tcp_counter_measures_receive_not_send():
  with socket.create_server(("127.0.0.1", 0)) as server:
    with socket.create_connection(server.getsockname(), timeout=2) as client:
      peer, _ = server.accept()
      with peer:
        before = _bytes_received(client)
        assert before is not None
        client.sendall(b"request")
        assert peer.recv(7) == b"request"
        peer.sendall(b"x" * 4096)
        with client.makefile("rb") as received:
          assert received.read(4096) == b"x" * 4096
        after = _bytes_received(client)
        assert after is not None and after - before == 4096
        assert client.getsockname()


@pytest.mark.database
@requires_tcp_info
async def test_postgres_lease_bytes_are_attributed_on_a_reused_connection():
  class ByteCounter:
    def __init__(self):
      self.counts: Counter[tuple[str, str]] = Counter()

    def add(self, value, attributes):
      self.counts[(attributes["origin"], attributes["operation"])] += value

  core = Core(settings.database_url, pool_pre_ping=True)
  counter = ByteCounter()
  core.telemetry = _Runtime(database_received=counter)  # type: ignore[arg-type]
  try:
    with core.bind():
      install_pool_traffic_metrics(core.engine.sync_engine)
      backend_ids = []
      for origin, operation, size in (
        ("http", "caldav.REPORT", 24_000),
        ("job", "inkcre.caldav.nextcloud-writeback.v1", 48_000),
      ):
        attrs = {}
        with (
          database_traffic_scope(origin, operation),
          database_traffic.observe_database_bytes(attrs),
        ):
          async with core.sessions.begin() as session:
            result = await session.execute(
              text("select pg_backend_pid(), repeat('x', :size)"), {"size": size}
            )
            pid, payload = result.one()
            backend_ids.append(pid)
            assert len(payload) == size
        assert attrs == {
          "inkcre.database.received_bytes": counter.counts[(origin, operation)]
        }

      assert backend_ids[0] == backend_ids[1]
      expected = {
        ("http", "caldav.REPORT"): 24_000,
        ("job", "inkcre.caldav.nextcloud-writeback.v1"): 48_000,
      }
      assert set(counter.counts) == {*expected, ("runtime", "database_pool")}
      for key, size in expected.items():
        assert size <= counter.counts[key] < size + 4000
  finally:
    await core.aclose()


@pytest.mark.parametrize("failure", [OperationalError("closed"), RuntimeError("driver")])
def test_diagnostic_socket_failure_does_not_replace_the_query_error(monkeypatch, failure):
  from unittest.mock import MagicMock

  counter = MagicMock()
  monkeypatch.setattr(current_core(), "telemetry", _Runtime(database_received=counter))
  socket_owner = MagicMock()
  socket_owner.fileno.side_effect = failure
  monkeypatch.setattr(database_traffic, "_TCP_INFO_OPTION", 11)
  with pytest.raises(ValueError, match="query failed"):
    with database_traffic.observe_direct_connection(socket_owner):
      raise ValueError("query failed")
  socket_owner.fileno.assert_called()
  counter.add.assert_not_called()


def test_nested_traffic_across_shared_transaction_and_failed_lease(monkeypatch):
  from types import SimpleNamespace
  from unittest.mock import Mock

  hooks = {}
  counter = Mock()
  monkeypatch.setattr(
    database_traffic, "_current_runtime", lambda: _Runtime(database_received=counter)
  )
  monkeypatch.setattr(database_traffic, "_TCP_INFO_OPTION", 11)
  monkeypatch.setattr(database_traffic, "_bytes_received", lambda conn: conn.received)
  monkeypatch.setattr(
    database_traffic,
    "event",
    SimpleNamespace(listen=lambda engine, name, callback: hooks.update({name: callback})),
  )
  install_pool_traffic_metrics(Mock(dialect=SimpleNamespace(driver="psycopg")))
  driver = SimpleNamespace(received=100)
  entry = SimpleNamespace(driver_connection=driver, info={})
  http, tool, failed = {}, {}, {}
  with (
    database_traffic_scope("http", "sinks.POST"),
    database_traffic.observe_database_bytes(http),
  ):
    with database_traffic.observe_direct_connection(Mock(received=11)):
      pass
    with database_traffic.observe_database_bytes(tool):
      hooks["checkout"](None, entry, None)
      driver.received += 10
      for count in [40, 60]:
        with database_traffic.database_function("notes_texts"):
          driver.received += count
      with database_traffic.database_function("notes_add"):
        driver.received += 1
      driver.received += 5
      hooks["invalidate"](None, entry, None)
      hooks["checkin"](None, entry)
    with database_traffic_scope("job", "independent"):
      with database_traffic.observe_direct_connection(Mock(received=5)):
        pass
  assert http == {"inkcre.database.received_bytes": 127}
  assert tool == {
    "inkcre.database.received_bytes": 116,
    "inkcre.database.functions": "notes_texts=2/100,notes_add=1/1",
  }
  assert [c.args[0] for c in counter.add.call_args_list] == [11, 100, 116, 5]
  with database_traffic.observe_database_bytes(failed):
    hooks["checkout"](None, entry, None)
    driver.received = None
    hooks["invalidate"](None, entry, None)
    hooks["checkin"](None, entry)
  assert failed == {"inkcre.database.incomplete": 1}


def test_event_omits_unavailable_samples_and_bounds_function_summary(monkeypatch):
  from unittest.mock import Mock

  monkeypatch.setattr(
    database_traffic, "_current_runtime", lambda: _Runtime(database_received=Mock())
  )
  monkeypatch.setattr(database_traffic, "_TCP_INFO_OPTION", 11)
  monkeypatch.setattr(database_traffic, "_bytes_received", lambda conn: conn.size)
  empty, summary = {}, {}
  with database_traffic.observe_database_bytes(empty):
    pass
  assert not empty
  with database_traffic.observe_database_bytes(summary):
    for i in range(9):
      with (
        database_traffic.database_function(f"notes_fn{i}"),
        database_traffic.observe_direct_connection(Mock(size=i)),
      ):
        pass
    with database_traffic.database_function("invalid(private content)"):
      pass
  assert summary["inkcre.database.received_bytes"] == 36
  assert summary["inkcre.database.omitted_functions"] == 1
  assert summary["inkcre.database.functions"] == ",".join(
    f"notes_fn{i}=1/{i}" for i in range(8, 0, -1)
  )
