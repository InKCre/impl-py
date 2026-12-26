import asyncio
from contextlib import nullcontext
from functools import partial
import os
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy.engine import make_url

from app.database_contract.connection import database_connection
from app.health import ReadinessProbe, check_database_readiness
from app.runtime import RuntimePhase, RuntimeStatus


@pytest.fixture
def readyz_app(monkeypatch):
  import run

  factory = partial(ReadinessProbe, os.environ["INKCRE_TEST_DATABASE_URL"])
  checker = factory()
  monkeypatch.setattr(run, "ReadinessProbe", factory)
  monkeypatch.setattr(run.api_app.state, "database_readiness_probe", checker, raising=False)
  monkeypatch.setattr(run, "RUNTIME_STATUS", RuntimeStatus(RuntimePhase.READY, "ready"))
  monkeypatch.setattr(run.api_app.state, "database_readiness", None, raising=False)
  monkeypatch.setattr(run.api_app.state, "database_probe", None, raising=False)
  yield run.api_app
  run.api_app.state.database_readiness_probe.close()


@pytest.mark.database
def test_readyz_detects_committed_database_contract_drift(readyz_app):
  owner_url = os.environ["MIGRATION_DATABASE_URL"]
  client = TestClient(readyz_app)
  assert client.get("/readyz").status_code == 200

  with database_connection(owner_url) as owner:
    owner.execute("REVOKE INSERT ON inkcre_internal.publication_snapshots FROM inkcre_core")
    owner.commit()
    try:
      response = client.get("/readyz")
      assert response.status_code == 503
      assert response.json()["database"]["privileges"]["problems"] == [
        "internal_table_acl:publication_snapshots:inkcre_core"
      ]
    finally:
      owner.execute("GRANT INSERT ON inkcre_internal.publication_snapshots TO inkcre_core")
      owner.commit()

    assert client.get("/readyz").status_code == 200
    original = owner.execute(
      "SELECT nickname FROM inkcre.storages WHERE id = -4"
    ).fetchone()
    assert original is not None
    owner.execute("UPDATE inkcre.storages SET nickname = '*drift*' WHERE id = -4")
    owner.commit()
    try:
      response = client.get("/readyz")
      assert response.status_code == 503
      assert response.json()["database"]["catalog"]["problems"] == ["storage:-4"]
    finally:
      owner.execute(
        "UPDATE inkcre.storages SET nickname = %s WHERE id = -4",
        original,
      )
      owner.commit()

  assert client.get("/readyz").status_code == 200


@pytest.mark.database
def test_readyz_detects_missing_builtin_storage(readyz_app, monkeypatch):
  client = TestClient(readyz_app)
  assert client.get("/readyz").status_code == 200

  with (
    database_connection(os.environ["INKCRE_TEST_DATABASE_URL"]) as connection,
    connection.transaction(force_rollback=True),
    monkeypatch.context() as patch,
  ):
    deletion = connection.execute("DELETE FROM inkcre.storages WHERE id = -4")
    assert deletion.rowcount == 1
    # Use the same transaction so the deletion and any FK effects can be rolled back.
    patch.setattr(
      readyz_app.state.database_readiness_probe,
      "_connect",
      lambda *args, **kw: nullcontext(connection),
    )
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json()["database"]["catalog"]["problems"] == ["storage:-4"]

  assert client.get("/readyz").status_code == 200


@pytest.mark.database
def test_readyz_returns_503_while_catalog_is_locked(readyz_app, monkeypatch, async_runner):
  from app.settings import settings

  async def scenario():
    async with httpx.AsyncClient(
      transport=httpx.ASGITransport(app=readyz_app), base_url="http://test"
    ) as client:
      assert (await client.get("/readyz")).status_code == 200

      with (
        database_connection(os.environ["MIGRATION_DATABASE_URL"]) as owner,
        monkeypatch.context() as patch,
      ):
        owner.execute("LOCK TABLE inkcre.storages IN ACCESS EXCLUSIVE MODE")
        patch.setattr(settings, "readyz_timeout_seconds", 0.25)
        response = await asyncio.wait_for(client.get("/readyz"), timeout=2)
        assert response.status_code == 503
        assert response.json()["database"]["reason"] == "probe_timeout"
        assert response.json()["runtime"]["phase"] == "ready"
        result = await asyncio.wait_for(
          asyncio.to_thread(
            check_database_readiness,
            os.environ["INKCRE_TEST_DATABASE_URL"],
            timeout_seconds=0.25,
          ),
          timeout=2,
        )
        assert result.components["database"]["reason"] == "probe_timeout"

      assert (await client.get("/readyz")).status_code == 200

  async_runner.run(scenario())


@pytest.mark.database
def test_readyz_reuses_connection_and_recovers_after_disconnect(readyz_app):
  client = TestClient(readyz_app)
  checker = readyz_app.state.database_readiness_probe
  assert client.get("/readyz").status_code == 200
  connection = checker._connection
  assert connection is not None
  assert client.get("/readyz").status_code == 200
  assert checker._connection is connection

  with database_connection(os.environ["MIGRATION_DATABASE_URL"]) as owner:
    terminated = owner.execute(
      "SELECT pg_terminate_backend(%s, 1000)", (connection.info.backend_pid,)
    ).fetchone()
    assert terminated == (True,)
  assert client.get("/readyz").status_code == 200
  assert checker._connection is not connection


@pytest.mark.database
def test_readyz_abandons_unresponsive_transport_on_timeout_and_shutdown(
  readyz_app, monkeypatch, async_runner
):
  import run

  monkeypatch.setattr(run, "bootstrap_when_database_is_ready", AsyncMock())
  monkeypatch.setattr(run.JobManager, "shutdown", AsyncMock())
  monkeypatch.setattr(run, "drain_scheduler", AsyncMock())
  monkeypatch.setattr(run.SinkManager, "shutdown", AsyncMock())
  monkeypatch.setattr(run.EXTENSION_HOST, "close_running", AsyncMock())
  monkeypatch.setattr(run.PeerManager, "clear_self_lease", AsyncMock())
  monkeypatch.setattr(run.CORE, "aclose", AsyncMock())

  async def scenario():
    target = make_url(os.environ["INKCRE_TEST_DATABASE_URL"])
    connections = set()
    response_dropped = asyncio.Event()
    disconnected = asyncio.Event()
    blocked = False

    async def forward(reader, writer, *, from_database: bool = False):
      while data := await reader.read(65536):
        if blocked and from_database:
          response_dropped.set()
        else:
          writer.write(data)
          await writer.drain()

    async def relay(reader, writer):
      task = asyncio.current_task()
      assert task is not None
      connections.add(task)
      upstream, destination = await asyncio.open_connection(target.host, target.port)
      streams = [
        asyncio.create_task(forward(reader, destination)),
        asyncio.create_task(forward(upstream, writer, from_database=True)),
      ]
      try:
        await asyncio.wait(streams, return_when=asyncio.FIRST_COMPLETED)
      finally:
        for stream in streams:
          stream.cancel()
        await asyncio.gather(*streams, return_exceptions=True)
        destination.close()
        writer.close()
        connections.discard(task)
        disconnected.set()

    server = await asyncio.start_server(relay, "127.0.0.1", 0)
    proxy_url = target.set(
      host="127.0.0.1", port=server.sockets[0].getsockname()[1]
    ).render_as_string(hide_password=False)
    monkeypatch.setattr(run, "ReadinessProbe", partial(ReadinessProbe, proxy_url))
    try:
      async with (
        server,
        httpx.AsyncClient(
          transport=httpx.ASGITransport(app=readyz_app), base_url="http://test"
        ) as client,
      ):
        async with run.lifespan(readyz_app):
          run.RUNTIME_STATUS.set(RuntimePhase.READY, "ready")
          assert (await client.get("/readyz")).status_code == 200
          previous = readyz_app.state.database_readiness_probe

          monkeypatch.setattr(run.settings, "readyz_timeout_seconds", 0.25)
          blocked = True
          request = asyncio.create_task(client.get("/readyz"))
          await asyncio.wait_for(response_dropped.wait(), timeout=2)
          response = await asyncio.wait_for(request, timeout=2)
          assert response.status_code == 503
          assert response.json()["database"]["reason"] == "probe_timeout"
          await asyncio.wait_for(disconnected.wait(), timeout=2)

          blocked = False
          monkeypatch.setattr(run.settings, "readyz_timeout_seconds", 5)
          assert (await client.get("/readyz")).status_code == 200
          assert readyz_app.state.database_readiness_probe is not previous

          blocked = True
          response_dropped.clear()
          request = asyncio.create_task(client.get("/readyz"))
          await asyncio.wait_for(response_dropped.wait(), timeout=2)
          shutdown_probe = readyz_app.state.database_probe
          shutdown_started = asyncio.get_running_loop().time()

        assert asyncio.get_running_loop().time() - shutdown_started < 2
        result = await asyncio.wait_for(asyncio.shield(shutdown_probe), timeout=2)
        assert not result.ready
        assert (await asyncio.wait_for(request, timeout=2)).status_code == 503
    finally:
      for task in list(connections):
        task.cancel()
      await asyncio.gather(*connections, return_exceptions=True)

  async_runner.run(asyncio.wait_for(scenario(), timeout=10))
