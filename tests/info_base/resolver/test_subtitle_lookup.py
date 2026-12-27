"""OpenSubtitles requests and confidence gates using an offline transport."""

import json
from unittest.mock import Mock

import httpx
from pydantic import SecretStr
import pytest

from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupConfig,
  OpenSubtitlesLookupProvider,
  SubtitleLookupMatch,
  compute_opensubtitles_hash,
)
from inkcre_core.business.info_base.resolver.video_media import SubtitleCue


VIDEO = bytes(131_072)
MOVIE_HASH = "0000000000020000"
API = "/api/v1"
SHORT_CAPTION = "1\n00:00:04,000 --> 00:00:07,000\n<i>Text</i>\n"
LONG_CAPTION = "WEBVTT\n\n00:01:40.000 --> 00:02:00.000\nText\n"


async def _lookup(
  video: bytes,
  *responses: httpx.Response | httpx.HTTPError,
  authenticated: bool = False,
  query: str | None = None,
  duration: int | None = None,
) -> SubtitleLookupMatch | None:
  serve = Mock(side_effect=responses)
  provider = OpenSubtitlesLookupProvider(
    OpenSubtitlesLookupConfig(
      api_key=SecretStr("test-key"),
      username="movie-user" if authenticated else None,
      password=SecretStr("test-pass") if authenticated else None,
    ),
    transport=httpx.MockTransport(serve),
  )
  match = await provider.lookup(video, query=query, video_duration_ms=duration)
  assert serve.call_count == len(responses)
  for call in serve.call_args_list:
    request: httpx.Request = call.args[0]
    assert request.headers["user-agent"] == "InKCre v0.15.0"
    assert request.extensions["timeout"]["connect"] == 5
    if request.url.path.startswith(f"{API}/"):
      assert request.url.host in ("api.opensubtitles.com", "vip-api.opensubtitles.com")
      assert request.headers["api-key"] == "test-key"
    else:
      assert "api-key" not in request.headers and "authorization" not in request.headers
  return match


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


@pytest.mark.parametrize(
  ("authenticated", "duration", "attributes"),
  [
    (True, None, {"moviehash_match": True}),
    (False, None, {"moviehash": MOVIE_HASH}),
    (False, 900_000, {"moviehash_match": True, "language": "en"}),
  ],
)
async def test_hash_match_needs_neither_title_nor_matching_duration(
  authenticated, duration, attributes
):
  search = _hits(7, **attributes)
  login = httpx.Response(200, json={"token": "jwt-from-provider"})
  download = _link(7)
  file = httpx.Response(200, text=SHORT_CAPTION)
  result = await _lookup(
    VIDEO,
    search,
    *([login] if authenticated else []),
    download,
    file,
    authenticated=authenticated,
    duration=duration,
  )
  assert search.request.method == "GET" and search.request.url.path == f"{API}/subtitles"
  assert dict(search.request.url.params) == {
    "moviehash": MOVIE_HASH,
    "languages": "zh-cn,zh-tw,en",
  }
  if authenticated:
    assert login.request.method == "POST" and login.request.url.path == f"{API}/login"
    assert json.loads(login.request.content) == {
      "username": "movie-user",
      "password": "test-pass",
    }
  assert (
    download.request.method == "POST" and download.request.url.path == f"{API}/download"
  )
  assert json.loads(download.request.content) == {"file_id": 7}
  assert download.request.headers.get("authorization") == (
    "Bearer jwt-from-provider" if authenticated else None
  )
  assert str(file.request.url) == "https://files.example/7"
  assert result == SubtitleLookupMatch(
    cues=(SubtitleCue(4000, 7000, "Text"),),
    match_method="moviehash",
    external_file_id=7,
    moviehash=MOVIE_HASH,
    subtitle_end_ms=7000,
    language=attributes.get("language"),
    video_duration_ms=duration,
  )


@pytest.mark.parametrize("matching_duration", [True, False])
async def test_title_search_follows_hash_miss_and_checks_parsed_duration(matching_duration):
  title = _hits(
    8,
    9,
    language="en",
    release="Festival cut",
    feature_details={"title": "Example Film", "feature_type": "Movie"},
  )
  first, second = _link(8), _link(9)
  miss = _hits(99, moviehash_match=False)
  short = httpx.Response(200, text=SHORT_CAPTION)
  last = httpx.Response(200, text=LONG_CAPTION if matching_duration else SHORT_CAPTION)
  result = await _lookup(
    VIDEO,
    miss,
    title,
    first,
    short,
    second,
    last,
    query=" /videos/Example Film.mkv ",
    duration=120_000,
  )
  assert miss.request.url.params["moviehash"] == MOVIE_HASH
  assert title.request.url.params["query"] == "Example Film"
  assert [r.request.url.path for r in (miss, title)] == [f"{API}/subtitles"] * 2
  for download, file, expected in [(first, short, 8), (second, last, 9)]:
    assert download.request.url.path == f"{API}/download"
    assert json.loads(download.request.content) == {"file_id": expected}
    assert file.request.url.path == f"/{expected}"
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


@pytest.mark.parametrize("off_site", [False, True])
async def test_search_only_replays_canonical_redirect_on_original_endpoint(off_site):
  host = "other.example" if off_site else "api.opensubtitles.com"
  location = f"https://{host}{API}/subtitles?languages=en&moviehash={MOVIE_HASH}"
  redirect = httpx.Response(301, headers={"Location": location})
  responses = [redirect] if off_site else [redirect, _hits()]
  assert await _lookup(VIDEO, *responses) is None
  for response in responses:
    assert response.request.url.host == "api.opensubtitles.com"
    assert response.request.url.params["moviehash"] == MOVIE_HASH


@pytest.mark.parametrize(
  ("advertised_host", "download_host"),
  [
    ("vip-api.opensubtitles.com", "vip-api.opensubtitles.com"),
    ("other.example", "api.opensubtitles.com"),
  ],
)
async def test_login_stays_on_official_api_and_download_redirect_has_no_credentials(
  advertised_host, download_host
):
  login = httpx.Response(200, json={"token": "user-token", "base_url": advertised_host})
  download = _link(7)
  redirect = httpx.Response(302, headers={"Location": "https://cdn.example/subtitle.srt"})
  file = httpx.Response(200, text=SHORT_CAPTION)
  match = await _lookup(
    VIDEO,
    _hits(7, moviehash_match=True),
    login,
    download,
    redirect,
    file,
    authenticated=True,
  )
  assert str(login.request.url) == f"https://api.opensubtitles.com{API}/login"
  assert str(download.request.url) == f"https://{download_host}{API}/download"
  assert download.request.headers["authorization"] == "Bearer user-token"
  assert redirect.request.url.host == "files.example"
  assert file.request.url.host == "cdn.example"
  assert match is not None and match.cues == (SubtitleCue(4000, 7000, "Text"),)


@pytest.mark.parametrize(
  ("title", "forced", "first_cue"),
  [
    ("Sintel", False, SHORT_CAPTION),
    ("Other title", False, SHORT_CAPTION),
    ("Sintel", True, SHORT_CAPTION),
    ("Sintel", False, ""),
  ],
)
async def test_duration_window_allows_credits_without_assuming_attribution(
  title, forced, first_cue
):
  hits = _hits(
    7, feature_details={"title": title, "feature_type": "Movie"}, foreign_parts_only=forced
  )
  late = "00:10:28,000 --> 00:10:29,800\nLast line\n"
  text = first_cue + "\n2\n" + late if first_cue else "1\n" + late
  match = await _lookup(
    b"", hits, _link(7), httpx.Response(200, text=text), query="Sintel", duration=888_000
  )
  assert match is not None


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
async def test_fuzzy_lookup_requires_meaningful_title_and_known_duration(query, duration):
  assert await _lookup(b"short bytes", query=query, duration=duration) is None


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
async def test_unavailable_http_or_auth_never_breaks_lookup(stage, status):
  failure = httpx.Response(status)
  responses = []
  if stage != "subtitles":
    responses.append(_hits(7, moviehash_match=True))
  if stage == "file":
    responses.append(httpx.Response(200, json={"link": "https://files.example/file"}))
  assert await _lookup(VIDEO, *responses, failure, authenticated=stage == "login") is None
  assert failure.request.url.path.endswith(f"/{stage}")


async def test_network_timeout_and_unparseable_api_response():
  assert await _lookup(VIDEO, httpx.ReadTimeout("timeout")) is None
  assert await _lookup(VIDEO, httpx.Response(200, text="unexpected")) is None
