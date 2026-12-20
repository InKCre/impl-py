"""OpenSubtitles requests and confidence gates using an offline transport."""

from collections.abc import Callable
import json

import httpx
from pydantic import SecretStr
import pytest

from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupConfig,
  OpenSubtitlesLookupProvider,
  SubtitleLookupMatch,
  SubtitleLookupProvider,
  compute_opensubtitles_hash,
)
from inkcre_core.business.info_base.resolver.video_media import SubtitleCue


VIDEO = bytes(131_072)
MOVIE_HASH = "0000000000020000"
API = "/api/v1"
SHORT_CAPTION = "1\n00:00:04,000 --> 00:00:07,000\n<i>Text</i>\n"
LONG_CAPTION = "WEBVTT\n\n00:01:40.000 --> 00:02:00.000\nText\n"


def _provider(
  handle: Callable[[httpx.Request], httpx.Response], *, authenticated: bool = False
) -> SubtitleLookupProvider:
  return OpenSubtitlesLookupProvider(
    OpenSubtitlesLookupConfig(
      api_key=SecretStr("test-key"),
      username="movie-user" if authenticated else None,
      password=SecretStr("test-pass") if authenticated else None,
    ),
    transport=httpx.MockTransport(handle),
  )


def _hits(*file_ids: int, **attributes: bool | str | dict[str, str]) -> httpx.Response:
  return httpx.Response(
    200,
    json={
      "data": [
        {"attributes": {"files": [{"file_id": id_}], **attributes}} for id_ in file_ids
      ]
    },
  )


def _link(file_id: int) -> httpx.Response:
  return httpx.Response(200, json={"link": f"https://files.example/{file_id}"})


def test_movie_hash_windows_endianness_and_uint64_overflow():
  assert compute_opensubtitles_hash(bytes(131_071)) is None
  assert compute_opensubtitles_hash(VIDEO) == MOVIE_HASH
  assert compute_opensubtitles_hash(b"\xff" * 131_072) == "000000000001c000"
  data = bytearray(131_080)
  data[:8] = b"\xff" * 8
  data[8:10] = b"\x01\x02"
  data[65_536:65_544] = b"\xff" * 8  # Outside both windows.
  data[-8:] = bytes.fromhex("0807060504030201")
  assert compute_opensubtitles_hash(bytes(data)) == "0102030405080910"


@pytest.mark.parametrize("authenticated", [True, False])
def test_hash_match_is_downloaded_without_duration_or_query(async_runner, authenticated):
  paths = []

  def handle(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    paths.append(path)
    assert request.headers["user-agent"] == "InKCre v0.15.0"
    assert request.extensions["timeout"]["connect"] == 5
    if request.url.host == "files.example":
      assert "api-key" not in request.headers
      assert "authorization" not in request.headers
      assert path == "/7"
      return httpx.Response(200, text=SHORT_CAPTION)
    assert request.headers["api-key"] == "test-key"
    if path == f"{API}/subtitles":
      assert request.method == "GET"
      assert dict(request.url.params) == {
        "moviehash": MOVIE_HASH,
        "languages": "zh-cn,zh-tw,en",
      }
      return (
        _hits(7, moviehash_match=True) if authenticated else _hits(7, moviehash=MOVIE_HASH)
      )
    if path == f"{API}/login":
      assert authenticated and request.method == "POST"
      assert json.loads(request.content) == {
        "username": "movie-user",
        "password": "test-pass",
      }
      return httpx.Response(200, json={"token": "jwt-from-provider"})
    assert path == f"{API}/download" and request.method == "POST"
    assert json.loads(request.content) == {"file_id": 7}
    assert request.headers.get("authorization") == (
      "Bearer jwt-from-provider" if authenticated else None
    )
    return _link(7)

  result = async_runner.run(_provider(handle, authenticated=authenticated).lookup(VIDEO))
  assert result == SubtitleLookupMatch(
    cues=(SubtitleCue(4000, 7000, "Text"),),
    match_method="moviehash",
    external_file_id=7,
    moviehash=MOVIE_HASH,
    subtitle_end_ms=7000,
  )
  assert paths == [
    f"{API}/subtitles",
    *([f"{API}/login"] if authenticated else []),
    f"{API}/download",
    "/7",
  ]


@pytest.mark.parametrize("matching_duration", [True, False])
def test_title_search_follows_hash_miss_and_checks_parsed_duration(
  async_runner, matching_duration
):
  requests = []

  def handle(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    requests.append((path, dict(request.url.params)))
    if path == f"{API}/subtitles":
      if "moviehash" in request.url.params:
        return _hits(99, moviehash_match=False)
      assert request.url.params["query"] == "Example Film"
      return _hits(
        8,
        9,
        language="en",
        release="Festival cut",
        feature_details={"title": "Example Film", "feature_type": "Movie"},
      )
    if path == f"{API}/download":
      file_id = json.loads(request.content)["file_id"]
      assert file_id in {8, 9}
      return _link(file_id)
    return httpx.Response(
      200, text=LONG_CAPTION if matching_duration and path == "/9" else SHORT_CAPTION
    )

  result = async_runner.run(
    _provider(handle).lookup(
      VIDEO, query=" /videos/Example Film.mkv ", video_duration_ms=120_000
    )
  )
  if matching_duration:
    assert result == SubtitleLookupMatch(
      cues=(SubtitleCue(100_000, 120_000, "Text"),),
      match_method="title_query",
      external_file_id=9,
      language="en",
      release="Festival cut",
      matched_title="Example Film",
      feature_type="Movie",
      query="Example Film",
      subtitle_end_ms=120_000,
      video_duration_ms=120_000,
    )
  else:
    assert result is None
  assert [path for path, _ in requests] == [
    f"{API}/subtitles",
    f"{API}/subtitles",
    f"{API}/download",
    "/8",
    f"{API}/download",
    "/9",
  ]


@pytest.mark.parametrize("off_site", [False, True])
def test_search_only_replays_canonical_redirect_on_original_endpoint(
  async_runner, off_site
):
  requests = []

  def handle(request: httpx.Request) -> httpx.Response:
    requests.append(request)
    assert request.url.host == "api.opensubtitles.com"
    assert request.headers["api-key"] == "test-key"
    if len(requests) == 1:
      host = "other.example" if off_site else request.url.host
      location = f"https://{host}{API}/subtitles?languages=en&moviehash={MOVIE_HASH}"
      return httpx.Response(301, headers={"Location": location})
    assert request.url.params["moviehash"] == MOVIE_HASH
    return _hits()

  assert async_runner.run(_provider(handle).lookup(VIDEO)) is None
  assert len(requests) == (1 if off_site else 2)


@pytest.mark.parametrize(
  ("advertised_host", "download_host"),
  [
    ("vip-api.opensubtitles.com", "vip-api.opensubtitles.com"),
    ("other.example", "api.opensubtitles.com"),
  ],
)
def test_login_routes_only_to_official_api_and_signed_file_redirect_has_no_credentials(
  async_runner, advertised_host, download_host
):
  def handle(request: httpx.Request) -> httpx.Response:
    route = request.url.path
    if route == f"{API}/subtitles":
      return _hits(7, moviehash_match=True)
    if route == f"{API}/login":
      return httpx.Response(200, json={"token": "user-token", "base_url": advertised_host})
    if route == f"{API}/download":
      assert request.url.host == download_host
      assert request.headers["api-key"] == "test-key"
      assert request.headers["authorization"] == "Bearer user-token"
      return _link(7)
    assert "api-key" not in request.headers and "authorization" not in request.headers
    if request.url.host == "files.example":
      return httpx.Response(302, headers={"Location": "https://cdn.example/subtitle.srt"})
    assert request.url.host == "cdn.example"
    return httpx.Response(200, text=SHORT_CAPTION)

  match = async_runner.run(_provider(handle, authenticated=True).lookup(VIDEO))
  assert match is not None and match.cues == (SubtitleCue(4000, 7000, "Text"),)


@pytest.mark.parametrize(
  ("title", "forced", "first_cue", "matched"),
  [
    ("Sintel", False, SHORT_CAPTION, True),
    ("Other title", False, SHORT_CAPTION, True),
    ("Sintel", True, SHORT_CAPTION, True),
    ("Sintel", False, "", True),
  ],
)
def test_duration_window_allows_credits_without_assuming_attribution(
  async_runner, title, forced, first_cue, matched
):
  def handle(request: httpx.Request) -> httpx.Response:
    if request.url.path == f"{API}/subtitles":
      return _hits(
        7,
        feature_details={"title": title, "feature_type": "Movie"},
        foreign_parts_only=forced,
      )
    if request.url.path == f"{API}/download":
      return _link(7)
    late = "00:10:28,000 --> 00:10:29,800\nLast line\n"
    text = first_cue + "\n2\n" + late if first_cue else "1\n" + late
    return httpx.Response(200, text=text)

  cues = async_runner.run(
    _provider(handle).lookup(b"", query="Sintel", video_duration_ms=888_000)
  )
  assert bool(cues) is matched


@pytest.mark.parametrize(
  ("query", "duration"),
  [
    (None, 120_000),
    (" ", 120_000),
    ("Movie", None),
    ("Movie", 59_999),
    ("Screen Recording 2026.mov", 120_000),
    ("VID_20260901.mp4", 120_000),
  ],
)
def test_fuzzy_lookup_requires_meaningful_title_and_known_duration(
  async_runner, query, duration
):
  def handle(_: httpx.Request) -> httpx.Response:
    pytest.fail("lookup should never query external titles for this input")

  assert (
    async_runner.run(
      _provider(handle).lookup(b"short bytes", query=query, video_duration_ms=duration)
    )
    is None
  )


@pytest.mark.parametrize(
  ("stage", "status"),
  [
    ("subtitles", 429),
    ("login", 401),
    ("download", 401),
    ("download", 403),
    ("download", 406),
    ("download", 429),
    ("file", 403),
  ],
)
def test_unavailable_http_or_auth_never_breaks_lookup(async_runner, stage, status):
  def handle(request: httpx.Request) -> httpx.Response:
    path = request.url.path.rsplit("/", 1)[-1]
    if path == stage:
      return httpx.Response(status)
    if path == "subtitles":
      return _hits(7, moviehash_match=True)
    if path == "download":
      return httpx.Response(200, json={"link": "https://files.example/file"})
    pytest.fail(f"unexpected request {request.url}")

  lookup = _provider(handle, authenticated=stage == "login")
  assert async_runner.run(lookup.lookup(VIDEO)) is None


def test_moviehash_match_is_not_rejected_by_duration_mismatch(async_runner):
  def handle(request: httpx.Request) -> httpx.Response:
    if request.url.path == f"{API}/subtitles":
      return _hits(7, moviehash_match=True, language="en")
    if request.url.path == f"{API}/download":
      return _link(7)
    return httpx.Response(200, text=SHORT_CAPTION)

  match = async_runner.run(_provider(handle).lookup(VIDEO, video_duration_ms=900_000))
  assert match is not None
  assert match.match_method == "moviehash"
  assert match.subtitle_end_ms == 7_000
  assert match.video_duration_ms == 900_000


def test_network_timeout_and_unparseable_api_response(async_runner):
  def timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timeout", request=request)

  assert async_runner.run(_provider(timeout).lookup(VIDEO)) is None
  assert (
    async_runner.run(
      _provider(lambda _: httpx.Response(200, text="unexpected")).lookup(VIDEO)
    )
    is None
  )
