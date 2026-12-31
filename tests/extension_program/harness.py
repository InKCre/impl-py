"""Run one extension behind a real MCP Sink on loopback TCP."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import import_module
from importlib.metadata import EntryPoint
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI
import httpx
from mcp.client import Client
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
from tests.loopback import serve
from tests.mcp_support import call_tool, connect_mcp

QUERY = "query_extensions"
ACTION = "run_extension_action"


def _script(code: str, fields: dict[str, object]) -> str:
  """Pass through scripts, or call one exported function with a Python dictionary."""
  return f"{code}({fields!r})" if fields else code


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

  async def tool(self, tool: str, *, error: bool = False, **arguments: object):
    return await call_tool(self.client, tool, error=error, **arguments)

  async def read(self, block: int):
    (row,) = (await self.tool("read_blocks", blocks=[block]))["results"]
    return row["content"]

  async def _call(self, tool: str, arguments: dict, error: bool) -> Any:
    response = await self.tool(tool, error=error, **arguments)
    return response if error else response["value"]

  async def query(self, script: str, *, error: bool = False, **fields: object) -> Any:
    return await self._call(QUERY, {"script": _script(script, fields)}, error)

  async def action(self, script: str, *, error: bool = False, **fields: object) -> Any:
    return await self._call(
      ACTION, {"script": _script(script, fields), "summary": "验收。"}, error
    )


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

  app = FastAPI(lifespan=lifespan)
  app.include_router(download_router)
  app.add_middleware(CoreMiddleware, core=CORE)
  async with serve(uvicorn.Config(app, log_config=access_log_config())) as origin:
    # A different host name shows that links use the Peer config, not the request.
    public = origin.replace("127.0.0.1", "localhost")
    peer_config = AsyncMock(return_value=CorePeerConfig(http_public_base_url=public))
    monkeypatch.setattr(PeerManager, "get_current_config_async", peer_config)
    async with (
      connect_mcp(f"{origin}/sinks/{sink_id}/mcp", pat) as client,
      httpx.AsyncClient(trust_env=False) as browser,
    ):
      yield ProgramClient(client, browser, sink, name, origin, public, peer_config)
