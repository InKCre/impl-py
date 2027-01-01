import json
from collections import Counter

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from extensions.webdav import protocol
from extensions.webdav.protocol import WebDAVClient, WebDAVError, WebDAVSourceConfig


def test_webdav_disconnect_recovery(monkeypatch, async_runner):
  calls = Counter()
  events = []
  monkeypatch.setattr(protocol, "_RECONNECT_DELAYS", (0, 0))
  monkeypatch.setattr(protocol, "emit_event", lambda name, data: events.append(data))

  async def handle(request):
    method = request.method
    calls[method] += 1
    body = await request.read()
    if method == "PROPFIND":
      assert body == protocol._PROPERTIES
      if calls[method] == 3:
        return web.Response(
          status=207,
          body=(
            b'<multistatus xmlns="DAV:"><response><href>/private/</href>'
            b"<propstat><prop><resourcetype><collection/></resourcetype></prop>"
            b"<status>HTTP/1.1 200 OK</status></propstat></response></multistatus>"
          ),
        )
    if request.path.endswith("denied"):
      return web.Response(status=403)
    if request.path.endswith("partial"):
      response = web.StreamResponse(headers={"Content-Length": "20"})
      await response.prepare(request)
      await response.write(b"abc")
      request.transport.close()
      return response
    request.transport.close()
    return web.Response(status=204)

  async def run():
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    async with TestServer(app, host="127.0.0.1") as server:
      root = str(server.make_url("/private/"))
      monkeypatch.setenv(
        "INKCRE_WEBDAV_CONNECTION_CHECK",
        json.dumps({"root_url": root, "username": "hidden", "password": "sensitive"}),
      )
      config = WebDAVSourceConfig(connection_id="CHECK", collection_url=root)
      async with WebDAVClient(config) as dav:
        assert await dav.list_directory("") == []
        assert [e["outcome"] for e in events] == ["retry", "retry", "reconnected"]
        assert events[0]["reason"] == "source_connection"
        assert events[0]["error.type"] == "ServerDisconnectedError"
        assert events[-1]["http.response.status_code"] == 207
        for method in ("GET", "PUT", "DELETE", "COPY", "MOVE", "MKCOL"):
          with pytest.raises(WebDAVError, match="source_connection"):
            async with dav.request(method, "resource", headers={}):
              pytest.fail("lost response was accepted")
          assert calls[method] == (3 if method == "GET" else 1)
        with pytest.raises(WebDAVError, match="403"):
          async with dav.request("GET", "denied", headers={}):
            pytest.fail("permission denied")
        assert events[-1]["http.response.status_code"] == 403
        with pytest.raises(WebDAVError, match="source_payload"):
          async with dav.request("GET", "partial", headers={}) as response:
            await response.read()
        assert events[-1]["operation"] == "response_body"
        assert calls["GET"] == 5
        for secret in ("private", "hidden", "sensitive", "resource", root):
          assert secret not in repr(events)

  async_runner.run(run())
