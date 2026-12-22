"""Use the kernel's actual per-socket counter and a reused PostgreSQL connection."""

import asyncio
from collections import Counter
import socket
import sys

import pytest
from psycopg import OperationalError
from sqlalchemy import text

from app.settings import settings
from inkcre_core import Core
from inkcre_core.libs.obsrv import database_traffic
from inkcre_core.libs.obsrv.database_traffic import (
  _bytes_received,
  database_traffic_scope,
  install_pool_traffic_metrics,
)
from inkcre_core.libs.obsrv.telemetry import _Runtime


requires_tcp_info = pytest.mark.skipif(sys.platform != "linux", reason="Linux TCP_INFO")


def test_already_closed_driver_socket_reports_no_sample(monkeypatch):
  class ClosedConnection:
    def fileno(self) -> int:
      raise OperationalError("the connection is closed")

  monkeypatch.setattr(database_traffic, "_TCP_INFO_OPTION", 11)
  assert _bytes_received(ClosedConnection()) is None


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
def test_postgres_lease_bytes_are_attributed_on_a_reused_connection():
  class ByteCounter:
    def __init__(self):
      self.counts: Counter[tuple[str, str]] = Counter()

    def add(self, value, attributes):
      self.counts[(attributes["origin"], attributes["operation"])] += value

  async def scenario():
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
          with database_traffic_scope(origin, operation):
            async with core.sessions.begin() as session:
              result = await session.execute(
                text("select pg_backend_pid(), repeat('x', :size)"), {"size": size}
              )
              pid, payload = result.one()
              backend_ids.append(pid)
              assert len(payload) == size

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

  asyncio.run(scenario())
