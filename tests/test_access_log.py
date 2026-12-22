"""Keep query parameters out of HTTP logs while retaining request diagnostics."""

import asyncio
import logging
from pathlib import Path
import socket
import subprocess
import sys

from fastapi import FastAPI, Response
import httpx
import pytest
import uvicorn

from app.access_log import access_log_config
from app.middleware import LoggingMiddleware
from inkcre_core.libs.obsrv.main import get_logger


def test_real_uvicorn_and_application_logs_omit_query() -> None:
  result = subprocess.run(  # noqa: S603
    [
      sys.executable,
      "-c",
      "import runpy, sys; runpy.run_path(sys.argv[1], run_name='__main__')",
      str(Path(__file__).resolve()),
    ],
    cwd=Path(__file__).resolve().parents[1],
    capture_output=True,
    text=True,
    check=True,
    timeout=15,
  )
  output = result.stdout
  assert '"GET /callback HTTP/1.1" 204 No Content' in output
  assert "Request started: GET /callback" in output
  assert "Request completed: GET /callback 204" in output
  for query_part in ("oauth_token", "search", "synthetic"):
    assert query_part not in output


async def probe() -> None:
  app = FastAPI()
  app.add_middleware(LoggingMiddleware)

  @app.get("/callback")
  async def callback() -> Response:
    return Response(status_code=204)

  with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(
      uvicorn.Config(
        app, http="h11", lifespan="off", log_config=access_log_config(), use_colors=False
      )
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
      logging.Formatter(
        "%(message)s %(status_code)s %(query_params)s",
        defaults={"status_code": "", "query_params": ""},
      )
    )
    logger = get_logger()
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)

    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
      async with asyncio.timeout(5):
        while not server.started:
          if task.done():
            await task
            raise RuntimeError("server exited before startup")
          await asyncio.sleep(0.01)
      async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(
          f"http://127.0.0.1:{sock.getsockname()[1]}/callback",
          params={"oauth_token": "synthetic", "search": "synthetic"},
        )
      assert response.status_code == 204
      assert response.headers["x-trace-id"]
    finally:
      server.should_exit = True
      await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("export", [False, True])
@pytest.mark.parametrize(
  "failure", [None, RuntimeError("body failed"), asyncio.CancelledError()]
)
def test_stream_lifetime_and_trace_restoration(monkeypatch, async_runner, export, failure):
  from unittest.mock import AsyncMock, MagicMock
  from opentelemetry.trace import Span

  from inkcre_core import current_core
  from inkcre_core.libs.obsrv import telemetry
  from inkcre_core.libs.obsrv.log_record import TRACE_ID

  messages = []
  tracer = MagicMock()
  span = MagicMock(spec=Span)
  span.set_attribute.side_effect = RuntimeError("observer unavailable")
  tracer.start_span.return_value = span
  runtime = telemetry._Runtime(tracer=tracer) if export else None
  monkeypatch.setattr(current_core(), "telemetry", runtime)

  async def stream(scope, receive, send):
    assert TRACE_ID.get() == scope["state"]["trace_id"] != "parent"
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"part", "more_body": True})
    assert messages == ["Request started", "headers", "part"]
    if failure is not None:
      raise failure
    await send({"type": "http.response.body", "body": b"end"})

  async def send(message):
    if message["type"] == "http.response.start":
      assert dict(message["headers"])[b"x-trace-id"].decode() == TRACE_ID.get()
      messages.append("headers")
    else:
      messages.append(message["body"].decode())

  def log(level, message, *args, **kwargs):
    messages.append(message.split(":")[0])
    if level == logging.ERROR:
      raise OSError("logging failed")

  middleware = LoggingMiddleware(stream)
  monkeypatch.setattr(middleware.logger.logger, "log", log)

  async def scenario():
    token = TRACE_ID.set("parent")
    try:
      scope = {"type": "http", "method": "GET", "path": "/stream"}
      call = middleware(scope, AsyncMock(), send)
      if failure is None:
        await call
        assert messages[-2:] == ["end", "Request completed"]
      else:
        with pytest.raises(type(failure)) as raised:
          await call
        assert raised.value is failure
        assert "Request completed" not in messages
      assert TRACE_ID.get() == "parent"
      assert span.end.call_count == int(export)
    finally:
      TRACE_ID.reset(token)

  async_runner.run(scenario())


if __name__ == "__main__":
  asyncio.run(probe())
