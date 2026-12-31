"""SDK bindings isolate concurrent deployments and preserve borrowed resources."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from inkcre_core import Core, CoreOptions, current_core
from inkcre_core.business.peer import PeerManager


async def test_concurrent_instances_keep_their_identity_and_restore_nested_scope():
  first = Core("postgresql+psycopg://one:one@127.0.0.1:1/one")
  second = Core("postgresql+psycopg://two:two@127.0.0.1:1/two")
  caller = current_core()

  async def work(core, other):
    with core.bind():
      assert PeerManager.get_current_peer_ref() == core.options.peer_id
      with other.bind():
        assert current_core() is other
      await asyncio.sleep(0)
      assert current_core() is core
      return PeerManager.get_current_peer_ref()

  try:
    result = await asyncio.gather(work(first, second), work(second, first))
    assert result == [first.options.peer_id, second.options.peer_id]
  finally:
    await first.aclose()
    await second.aclose()
  assert current_core() is caller
  with pytest.raises(RuntimeError, match="closed"):
    with first.bind():
      pass


async def test_borrowed_engine_is_not_disposed_and_options_are_explicit():
  engine = create_async_engine("postgresql+psycopg://borrowed:x@127.0.0.1:1/test")
  options = CoreOptions(peer_name="external-consumer")
  core = Core(engine, options=options)
  with patch.object(type(engine), "dispose", new_callable=AsyncMock) as dispose:
    await core.aclose()
    await core.aclose()
    dispose.assert_not_awaited()
  await engine.dispose()
  assert core.options == options
  assert replace(options, peer_name="another") != core.options


def test_legacy_imports_share_model_and_service_identity():
  from app.schemas.info_base.block import BlockModel as LegacyBlock
  from inkcre_core.schemas.info_base.block import BlockModel
  from app.business.info_base.main import InfoBaseManager as LegacyManager
  from inkcre_core.business.info_base.main import InfoBaseManager

  assert LegacyBlock is BlockModel
  assert LegacyManager is InfoBaseManager


async def test_asgi_binding_covers_lifespan_and_requests():
  from app.core import CoreMiddleware

  core = Core("postgresql+psycopg://test:x@127.0.0.1:1/test")

  async def application(scope, receive, send):
    await asyncio.sleep(0)
    assert current_core() is core

  async def receive():
    raise AssertionError("This probe does not receive HTTP data")

  async def send(message):
    raise AssertionError("This probe does not send HTTP data")

  middleware = CoreMiddleware(application, core)
  await middleware({"type": "lifespan"}, receive, send)
  await middleware({"type": "http"}, receive, send)
  await core.aclose()


async def test_scheduler_drains_callbacks_independently_of_logging(monkeypatch):
  from app import scheduler
  from inkcre_core.libs.obsrv.log_record import ENABLE_LOG_BACKEND, TRACE_ID

  service = Core(current_core().engine)
  monkeypatch.setattr(scheduler.scheduler, "start", lambda: None)
  entered = asyncio.get_running_loop().create_future()
  cleaned = asyncio.Event()

  async def work():
    assert TRACE_ID.get() == "poll" and not ENABLE_LOG_BACKEND.get()
    entered.set_result(current_core())
    try:
      await asyncio.Event().wait()
    finally:
      cleaned.set()

  callback = scheduler.scheduled_callback("poll", work, enable_backend=False)
  with service.bind():
    scheduler.start_scheduler()
  try:
    task = asyncio.ensure_future(callback())
    await asyncio.wait_for(entered, 2)
  finally:
    await scheduler.drain_scheduler()
    await service.aclose()
  assert entered.result() is service
  assert task.cancelled() and cleaned.is_set()
  await callback()  # late dispatch must not re-enter the closed Core


async def test_owned_connection_limit_prevents_temporary_overflow():
  url = "postgresql+psycopg://owned:x@127.0.0.1:1/test"
  with pytest.raises(ValueError, match="positive"):
    Core(url, pool_limit=0)
  with patch(
    "inkcre_core.context.create_async_engine", wraps=create_async_engine
  ) as create:
    core = Core(url, pool_limit=4)
    assert create.call_args.kwargs["pool_size"] == 4
    assert create.call_args.kwargs["max_overflow"] == 0
    with pytest.raises(ValueError, match="Core-owned"):
      Core(core.engine, pool_limit=4)
    await core.aclose()
