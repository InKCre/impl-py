"""Test-only composition helper for Extension-owned HTTP surfaces."""

from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
import typing

import fastapi
from fastapi.testclient import TestClient

from inkcre_extension_runtime_core_py import ExtensionBase


@dataclass
class _TestActiveModel:
  name: str
  config: dict[str, typing.Any]
  state: dict[str, typing.Any]

  async def update_config_async(self, value):
    self.config = dict(value)
    return self

  async def update_config_schema_async(self, _schema):
    return self

  async def read_state_async(self):
    return dict(self.state)

  async def mutate_state_async(self, transform):
    self.state = transform(dict(self.state))
    return dict(self.state)

  async def mutate_config_and_state_async(self, transform):
    self.config, self.state = transform(dict(self.config), dict(self.state))
    return dict(self.config), dict(self.state)


@dataclass
class PublishedExtension:
  client: TestClient
  unpublish: Callable[[], None]


def publish_extension(
  extension: type[ExtensionBase],
  config: dict[str, typing.Any] | None = None,
  *,
  raise_server_exceptions: bool = True,
  persist_config: bool = False,
) -> PublishedExtension:
  from app.core import CoreMiddleware
  from inkcre_core import current_core
  from tests.database import extension_config

  core = current_core()
  name = f"inkcre/{extension.__extid__}"
  values = dict(config or {})

  def unpublish() -> None:
    extension.unpublish()
    extension.unbind()
    extension.release_runtime()

  @asynccontextmanager
  async def lifespan(app: fastapi.FastAPI):
    # Start and dispose on the client's own loop, even on startup or request failure.
    async with AsyncExitStack() as cleanup:
      if persist_config:
        cleanup.enter_context(extension_config(name, values))
      cleanup.push_async_callback(core.engine.dispose)
      extension.bind(_TestActiveModel(name, values, {}))
      cleanup.callback(unpublish)
      cleanup.push_async_callback(extension.on_close)
      await extension.on_start_async(app)
      yield

  app = fastapi.FastAPI(lifespan=lifespan)
  app.add_middleware(CoreMiddleware, core=core)
  return PublishedExtension(
    TestClient(app, raise_server_exceptions=raise_server_exceptions), unpublish
  )
