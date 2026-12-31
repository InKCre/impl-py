"""Loopback Uvicorn server with the caller's real transport and lifespan."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import socket

import uvicorn


@asynccontextmanager
async def serve(config: uvicorn.Config) -> AsyncGenerator[str, None]:
  ready = asyncio.Event()

  class Server(uvicorn.Server):
    async def startup(self, sockets=None):
      await super().startup(sockets)
      ready.set()

  with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    server = Server(config)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
      await asyncio.wait_for(ready.wait(), timeout=10)
      assert server.started
      yield f"http://127.0.0.1:{listener.getsockname()[1]}"
    finally:
      server.should_exit = True
      await asyncio.wait_for(task, timeout=10)
