"""Keep query parameters out of HTTP logs while retaining request diagnostics."""

import asyncio
import logging
from pathlib import Path
import socket
import subprocess
import sys

from fastapi import FastAPI, Response
import httpx
import uvicorn

from app.access_log import access_log_config
from app.middleware import LoggingMiddleware
from inkcre_core.libs.obsrv.main import get_logger


def test_real_uvicorn_and_application_logs_omit_query() -> None:
  # Uvicorn's dictConfig closes existing handlers, so isolate its whole process.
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


if __name__ == "__main__":
  asyncio.run(probe())
