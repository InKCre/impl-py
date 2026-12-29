"""Run one extension behind a real MCP Sink on loopback TCP."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import EntryPoint
from pathlib import Path
import socket
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI
import httpx
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
import uvicorn

from app.access_log import access_log_config
from app.business.extension import EXTENSION_HOST, InstalledExtension
from app.business.extension.state import ExtensionParticipation, ExtensionStore
from app.business.sink import ExtensionMCPSink, MCPSink
from app.core import CORE, CoreMiddleware
from app.routes.download import ROUTER as download_router
from inkcre_core.business.peer import PeerManager
from inkcre_core.business.retrieval_program import close_retrieval_pool
from inkcre_core.schemas.peer import CorePeerConfig
from inkcre_core.schemas.sink import SinkModel

QUERY = "query_extensions"
ACTION = "run_extension_action"


@dataclass
class ProgramClient:
  client: Client
  browser: httpx.AsyncClient
  sink: MCPSink | ExtensionMCPSink
  extension: str
  origin: str
  public: str
  peer_config: AsyncMock

  def grant(self, *, write: bool) -> None:
    if isinstance(self.sink, ExtensionMCPSink):
      self.sink.update_config({**self.sink.config.model_dump(), "write": write})
    else:
      self.sink.update_config(
        {"pat": self.sink.config.pat, "extensions": {self.extension: {"write": write}}}
      )

  async def tools(self) -> dict[str, Any]:
    return {tool.name: tool for tool in (await self.client.list_tools()).tools}

  async def _call(self, tool: str, arguments: dict, error: bool) -> Any:
    result = await self.client.call_tool(tool, arguments)
    assert result.is_error == error, result
    assert result.structured_content is not None
    return result.structured_content if error else result.structured_content["value"]

  async def query(self, script: str, *, error: bool = False) -> Any:
    return await self._call(QUERY, {"script": script}, error)

  async def action(self, script: str, *, error: bool = False) -> Any:
    return await self._call(ACTION, {"script": script, "summary": "验收。"}, error)


@asynccontextmanager
async def serve_extension(
  monkeypatch, name: str, *, blocks: list[int] | None = None
) -> AsyncGenerator[ProgramClient, None]:
  short = name.rsplit("/", 1)[-1]
  module = f"extensions.{short}"
  entry = EntryPoint(short, f"{module}:Extension", "inkcre.core.extensions")
  source = import_module(module).__file__
  assert source is not None
  distribution = Mock(files=tuple(Path(source).parent.glob("*.py")))
  distribution.locate_file.side_effect = Path
  store = Mock(spec=ExtensionStore, set_participation_enabled=AsyncMock())
  monkeypatch.setattr(EXTENSION_HOST, "store", store)
  monkeypatch.setattr(EXTENSION_HOST, "running", {})
  selection = ExtensionParticipation(
    name=name,
    peer_id=CORE.options.peer_id,
    distribution="python",
    version="0.1.0",
    enabled=True,
  )
  sink_id = uuid4().int % 2**60
  pat = uuid4().hex
  sink: MCPSink | ExtensionMCPSink
  if blocks is not None:
    sink = ExtensionMCPSink(
      SinkModel(
        id=sink_id,
        type="core.mcp-extension.v1",
        config={"pat": pat, "extension": name, "blocks": blocks},
      )
    )
  else:
    sink = MCPSink(SinkModel(id=sink_id, type="core.mcp.v1", config={"pat": pat}))
  ready = asyncio.Event()

  @asynccontextmanager
  async def lifespan(app):
    with CORE.bind():
      running = await EXTENSION_HOST._start_acquired(
        app,
        InstalledExtension(name=name),
        selection,
        Mock(entry_point=entry),
        Mock(distribution=distribution, entry_point=entry),
      )
      running.phase = "active"
      await sink.on_start(app)
      try:
        yield
      finally:
        await sink.on_close()
        await EXTENSION_HOST.close_running()
        await close_retrieval_pool()

  class Server(uvicorn.Server):
    async def startup(self, sockets=None):
      await super().startup(sockets)
      ready.set()

  app = FastAPI(lifespan=lifespan)
  app.include_router(download_router)
  app.add_middleware(CoreMiddleware, core=CORE)
  server = Server(uvicorn.Config(app, log_config=access_log_config()))
  with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    # A different host name shows that links use the Peer config, not the request.
    public = f"http://localhost:{port}"
    peer_config = AsyncMock(return_value=CorePeerConfig(http_public_base_url=public))
    monkeypatch.setattr(PeerManager, "get_current_config_async", peer_config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
      await asyncio.wait_for(ready.wait(), timeout=10)
      async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {pat}"}) as wire:
        async with (
          Client(
            streamable_http_client(f"{origin}/sinks/{sink_id}/mcp", http_client=wire),
            mode="legacy",
          ) as client,
          httpx.AsyncClient() as browser,
        ):
          yield ProgramClient(client, browser, sink, name, origin, public, peer_config)
    finally:
      server.should_exit = True
      await task
