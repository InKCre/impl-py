import asyncio
from collections.abc import Awaitable, Callable, Mapping
import socket

import aiohttp
from aiohttp import web
import pytest

from inkcre_core.business.source import webpage
from inkcre_core.business.source.webpage import WebpageError, fetch_webpage

_PUBLIC_IP = "93.184.216.34"


@pytest.fixture
def serve_page(monkeypatch):
  """Route an approved test destination to a local HTTP server after IP validation."""

  def fetch(
    pages: Mapping[
      str, web.Response | Callable[[web.Request], Awaitable[web.StreamResponse]]
    ],
    *,
    host="article.example",
    path="/original",
    requests: list[web.Request] | None = None,
  ):
    async def run():
      async def respond(request):
        if requests is not None:
          requests.append(request)
        response = pages[request.path]
        if callable(response):
          return await response(request)
        return response

      application = web.Application()
      application.router.add_get("/{path:.*}", respond)
      runner = web.AppRunner(application)
      await runner.setup()
      try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        _, port = runner.addresses[0]
        loop = asyncio.get_running_loop()
        connect_local = loop.sock_connect

        async def resolve(host, port, **kwargs):
          if host == "blocked.example":
            ip = "192.168.1.3"
          else:
            assert host in {"article.example", "github.com"}
            ip = _PUBLIC_IP
          return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))]

        async def connect(sock, address):
          assert address == (_PUBLIC_IP, port)
          await connect_local(sock, ("127.0.0.1", port))

        monkeypatch.setattr(aiohttp.connector, "DefaultResolver", aiohttp.ThreadedResolver)
        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        monkeypatch.setattr(loop, "sock_connect", connect)
        return await fetch_webpage(f"http://{host}:{port}{path}"), port
      finally:
        await runner.cleanup()

    return asyncio.run(run())

  return fetch


def test_reads_redirected_article_without_cookies_or_proxy(serve_page, monkeypatch):
  monkeypatch.setenv("http_proxy", "http://blocked.example:8888")
  monkeypatch.setenv("no_proxy", "")
  redirect = web.Response(status=302, headers={"Location": "/original#section"})
  redirect.set_cookie("tracking", "set-by-redirect")
  original = web.Response(
    content_type="text/html",
    text="""
      <html><head><title>Field notes</title></head><body>
      <nav>Sign in • Other stories • Newsletter</nav>
      <article><h1>Field notes</h1>
        <p>We measured ten stations along the coast during winter.</p>
        <p>The northern station reported the earliest tide.</p>
        <aside>Subscribe to receive more links every morning.</aside>
        <p hidden>This is not visible text.</p>
      </article>
      <footer>Manage your subscription</footer></body></html>
    """,
  )
  requests = []
  result, port = serve_page(
    {"/tracking": redirect, "/original": original}, path="/tracking", requests=requests
  )
  assert result.url == f"http://article.example:{port}/original"
  assert result.title == "Field notes"
  assert "We measured ten stations along the coast during winter." in result.text
  assert "The northern station reported the earliest tide." in result.text
  assert "Subscribe" not in result.text
  assert "Manage your subscription" not in result.text
  assert "This is not visible text" not in result.text
  assert len(requests) == 2
  assert all("Cookie" not in request.headers for request in requests)
  assert all("Authorization" not in request.headers for request in requests)


def test_reads_github_readme_without_project_chrome(serve_page):
  response = web.Response(
    content_type="text/html",
    text="""
      <title>GitHub - lab/observatory</title><main>
      <div class="markdown-body">Project files and release history are listed here.</div>
      <div id="readme">
        <header>README</header>
        <article class="markdown-body"><h1>Observatory</h1>
          <p>Observatory models the daily cycles recorded at coastal stations.</p>
          <pre><code>observatory collect --station north</code></pre>
        </article>
      </div>
      </main>
    """,
  )
  result, _ = serve_page(
    {"/lab/observatory": response}, host="github.com", path=("/lab/observatory")
  )
  assert "daily cycles" in result.text
  assert "observatory collect --station north" in result.text
  assert "release history" not in result.text


@pytest.mark.parametrize("host", ["github.com", "article.example"])
def test_reads_opening_markdown_from_main_without_discussion(serve_page, host):
  response = web.Response(
    content_type="text/html",
    text="""
      <title>Document the tide sensor calibration</title>
      <main>
        <div>Project files and release history are listed here.</div>
        <div class="markdown-body" hidden>This draft has not been published.</div>
        <div class="comment-body markdown-body d-block">
          <h2>Summary</h2>
          <p>The tide sensor calibration is now recorded every morning.</p>
          <pre><code>interval = "daily"</code></pre>
        </div>
        <div class="comment-body markdown-body">
          <p>A reviewer suggested waiting until the next tidal cycle.</p>
        </div>
      </main>
    """,
  )
  path = "/lab/observatory/pull/12"
  result, _ = serve_page({path: response}, host=host, path=path)
  assert result.title == "Document the tide sensor calibration"
  assert 'interval = "daily"' in result.text
  assert "calibration is now recorded every morning" in result.text
  assert "release history" not in result.text
  assert "not been published" not in result.text
  assert "A reviewer suggested" not in result.text


@pytest.mark.parametrize(
  ("media_type", "body", "title"),
  [
    ("text/plain", "A record of the tide measurements from our stations.", "original"),
    ("text/markdown", "# Report\n\nA record of the tide measurements.", "Report"),
    (
      "text/html",
      "<title>Report</title><div class='post-content'>"
      "<p>This source records the morning readings at six coastal stations.</p>"
      "<p>The stations publish hourly reports, including observations and timestamps.</p>"
      "</div>",
      "Report",
    ),
  ],
)
def test_reads_public_text_media(serve_page, media_type, body, title):
  response = web.Response(content_type=media_type, text=body)
  result, _ = serve_page({"/original": response})
  assert result.title == title
  if media_type != "text/html":
    assert result.text == body
  else:
    assert "morning readings at six coastal stations" in result.text


def test_extracts_completed_server_streamed_html(serve_page):
  response = web.Response(
    content_type="text/html",
    text="""
      <title>Field notes</title>
      <!--$?--><template id="B:0"></template><!--/$-->
      <!--$?--><template id="B:1"></template><!--/$-->
      <div hidden id="S:0"><article>
        <p>We measured ten stations along the coast during winter.</p>
      </article></div>
      <div hidden id="S:1"><article>
        <p>This unpublished content never completed its boundary.</p>
      </article></div>
      <script>$RC("B:0","S:0"); $RC("B:2","S:1")</script>
    """,
  )
  result, _ = serve_page({"/original": response})
  assert result.title == "Field notes"
  assert result.text == "We measured ten stations along the coast during winter."


def test_reads_markdown_title_and_body_after_frontmatter(serve_page):
  response = web.Response(
    content_type="text/markdown",
    text=(
      '---\r\ntitle: "Real-time chat in Django, without Channels"\r\n'
      "image: /cover.png\r\n---\r\n\r\n"
      "The server sends messages as events over an open response."
    ),
  )
  result, _ = serve_page({"/original": response})
  assert result.title == "Real-time chat in Django, without Channels"
  assert result.text == "The server sends messages as events over an open response."


@pytest.mark.parametrize(
  ("host", "media_type", "body", "reason"),
  [
    (
      "article.example",
      "text/html",
      b"<title>Interesting article</title><main><h1>Interesting article</h1></main>",
      "no_readable_content",
    ),
    (
      "article.example",
      "text/html",
      b"<title>Just a moment...</title><main><p>Verify that you are a human</p></main>",
      "no_readable_content",
    ),
    (
      "github.com",
      "text/html",
      b"<main><p>Browse history, issues and files for this software project.</p></main>",
      "no_readable_content",
    ),
    (
      "github.com",
      "text/html",
      b"<main><div class='markdown-body'><em>No description provided.</em></div>"
      b"<div class='markdown-body'>A reviewer suggested waiting until the next tidal cycle."
      b"</div>"
      b"</main>",
      "no_readable_content",
    ),
    ("article.example", "application/pdf", b"%PDF-1.7", "unsupported_media_type"),
    ("article.example", "text/plain", b"404: Not Found", "no_readable_content"),
    ("article.example", "text/plain", b"\x00\x01", "no_readable_content"),
  ],
)
def test_rejects_non_source_content(serve_page, host, media_type, body, reason):
  with pytest.raises(WebpageError, match=f"^{reason}$") as error:
    serve_page({"/original": web.Response(content_type=media_type, body=body)}, host=host)
  assert error.value.reason == reason


@pytest.mark.parametrize(
  ("host", "reason"),
  [
    ("127.0.0.1", "non_public_address"),
    ("[::ffff:127.0.0.1]", "non_public_address"),
    ("[ff02::1]", "non_public_address"),
    ("100.64.0.1", "non_public_address"),
    ("blocked.example", "non_public_address"),
    ("person:secret@article.example", "invalid_url"),
  ],
)
def test_rejects_disallowed_targets_before_connecting(serve_page, host, reason):
  with pytest.raises(WebpageError, match=f"^{reason}$"):
    serve_page({}, host=host)


@pytest.mark.parametrize(
  ("target", "reason"),
  [
    ("http://blocked.example/original", "non_public_address"),
    ("http://169.254.169.254/original", "non_public_address"),
    ("http://someone:secret@article.example/original", "invalid_url"),
    ("file:///etc/hosts", "invalid_url"),
  ],
)
def test_applies_connection_checks_to_redirects(serve_page, target, reason):
  response = web.Response(status=302, headers={"Location": target})
  with pytest.raises(WebpageError, match=f"^{reason}$"):
    serve_page({"/original": response})


def test_caps_redirects(serve_page, monkeypatch):
  monkeypatch.setattr(webpage, "_MAX_REDIRECTS", 2)
  requests = []

  async def again(_):
    return web.Response(status=302, headers={"Location": "/original"})

  with pytest.raises(WebpageError, match="^redirect_limit$"):
    serve_page({"/original": again}, requests=requests)
  assert len(requests) == 3


@pytest.mark.parametrize("chunked", [False, True])
def test_caps_response_bytes(serve_page, monkeypatch, chunked):
  monkeypatch.setattr(webpage, "_MAX_RESPONSE_BYTES", 12)

  async def long_response(request):
    response = web.StreamResponse(headers={"Content-Type": "text/plain"})
    if chunked:
      response.enable_chunked_encoding()
    else:
      response.content_length = 18
    await response.prepare(request)
    await response.write(b"123456789")
    await response.write(b"123456789")
    return response

  with pytest.raises(WebpageError, match="^response_too_large$"):
    serve_page({"/original": long_response})


def test_reports_non_success_without_response_url(serve_page):
  with pytest.raises(WebpageError, match="^http_403$"):
    serve_page({"/original": web.Response(status=403, text="Access denied")})


def test_caps_time_spent_reading(serve_page, monkeypatch):
  monkeypatch.setattr(webpage, "_TIMEOUT_SECONDS", 0.1)

  async def slow_response(request):
    response = web.StreamResponse(headers={"Content-Type": "text/plain"})
    await response.prepare(request)
    await asyncio.sleep(0.2)
    return response

  with pytest.raises(WebpageError, match="^timeout$"):
    serve_page({"/original": slow_response})
