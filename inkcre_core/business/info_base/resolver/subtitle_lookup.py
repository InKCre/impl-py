"""Optional subtitle lookup for video organization."""

from collections.abc import Iterator
import re
from struct import iter_unpack
from typing import Protocol

import httpx
import pydantic

from .video_media import SubtitleCue, parse_subtitles


class SubtitleLookupProvider(Protocol):
  async def lookup(
    self,
    video_bytes: bytes,
    *,
    query: str | None = None,
    video_duration_ms: int | None = None,
  ) -> tuple[SubtitleCue, ...]: ...


_HASH_WINDOW = 65_536
_MIN_QUERY_DURATION_MS = 60_000
_MAX_CANDIDATES = 3
_MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
_VIDEO_EXTENSION = re.compile(r"\.(?:avi|m4v|mkv|mov|mp4|mpeg|mpg|ts|webm|wmv)$", re.I)
_CAPTURE_NAME = re.compile(
  r"^(?:screen[\s._-]*(?:recording|capture)|screencast|"
  r"(?:dsc|img|mov|vid|video|recording)[\s._-]*\d)",
  re.I,
)


def compute_opensubtitles_hash(data: bytes) -> str | None:
  """Compute the OpenSubtitles unsigned little-endian 64-bit movie hash."""
  if len(data) < 2 * _HASH_WINDOW:
    return None
  view = memoryview(data)
  checksum = len(data)
  for window in (view[:_HASH_WINDOW], view[-_HASH_WINDOW:]):
    checksum += sum(word for (word,) in iter_unpack("<Q", window))
  return f"{checksum & ((1 << 64) - 1):016x}"


class OpenSubtitlesLookupConfig(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  api_key: pydantic.SecretStr
  username: str | None = None
  password: pydantic.SecretStr | None = None
  base_url: str = "https://api.opensubtitles.com/api/v1"
  user_agent: str = "InKCre v0.15.0"
  languages: tuple[str, ...] = ("zh-cn", "zh-tw", "en")


class _SubtitleFile(pydantic.BaseModel):
  file_id: int = pydantic.Field(gt=0)


class _SubtitleAttributes(pydantic.BaseModel):
  files: tuple[_SubtitleFile, ...] = ()
  moviehash_match: bool = pydantic.Field(default=False, strict=True)
  moviehash: str | None = None


class _SearchHit(pydantic.BaseModel):
  attributes: _SubtitleAttributes


class _SearchResponse(pydantic.BaseModel):
  data: tuple[_SearchHit, ...]


class _LoginResponse(pydantic.BaseModel):
  token: str = pydantic.Field(min_length=1)


class _DownloadResponse(pydantic.BaseModel):
  link: pydantic.HttpUrl


def _candidate_files(
  hits: tuple[_SearchHit, ...], *, moviehash: str | None = None
) -> Iterator[int]:
  seen: set[int] = set()
  for hit in hits:
    attrs = hit.attributes
    if moviehash is not None and not (
      attrs.moviehash_match or (attrs.moviehash or "").lower() == moviehash
    ):
      continue
    for file in attrs.files:
      if file.file_id not in seen:
        seen.add(file.file_id)
        yield file.file_id
        if len(seen) == _MAX_CANDIDATES:
          return


def _meaningful_query(query: str | None) -> str | None:
  if query is None:
    return None
  title = _VIDEO_EXTENSION.sub("", query.strip().replace("\\", "/").rsplit("/", 1)[-1])
  if (
    sum(character.isalnum() for character in title) < 2
    or not any(character.isalpha() for character in title)
    or _CAPTURE_NAME.match(title)
  ):
    return None
  return title


class OpenSubtitlesLookupProvider:
  """REST API v1 lookup with hash priority and duration-checked title matches."""

  def __init__(
    self,
    config: OpenSubtitlesLookupConfig,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
  ) -> None:
    self._config = config
    self._transport = transport

  async def lookup(
    self,
    video_bytes: bytes,
    *,
    query: str | None = None,
    video_duration_ms: int | None = None,
  ) -> tuple[SubtitleCue, ...]:
    moviehash = compute_opensubtitles_hash(video_bytes)
    title = (
      _meaningful_query(query)
      if video_duration_ms is not None and video_duration_ms >= _MIN_QUERY_DURATION_MS
      else None
    )
    if moviehash is None and title is None:
      return ()

    try:
      headers = {"Api-Key": self._config.api_key.get_secret_value()}
      async with httpx.AsyncClient(
        base_url=self._config.base_url,
        headers={"User-Agent": self._config.user_agent},
        timeout=httpx.Timeout(10, connect=5),
        transport=self._transport,
      ) as client:
        if moviehash is not None:
          hits = await self._search(client, headers, {"moviehash": moviehash})
          files = tuple(_candidate_files(hits, moviehash=moviehash))
          if files:
            return await self._find_subtitle(client, headers, files)

        if title is not None and video_duration_ms is not None:
          hits = await self._search(client, headers, {"query": title})
          return await self._find_subtitle(
            client, headers, tuple(_candidate_files(hits)), duration_ms=video_duration_ms
          )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
      return ()
    return ()

  async def _search(
    self, client: httpx.AsyncClient, headers: dict[str, str], params: dict[str, str]
  ) -> tuple[_SearchHit, ...]:
    if self._config.languages:
      params["languages"] = ",".join(self._config.languages)
    response = await client.get("subtitles", params=params, headers=headers)
    response.raise_for_status()
    return _SearchResponse.model_validate_json(response.content).data

  async def _find_subtitle(
    self,
    client: httpx.AsyncClient,
    headers: dict[str, str],
    files: tuple[int, ...],
    *,
    duration_ms: int | None = None,
  ) -> tuple[SubtitleCue, ...]:
    if not files:
      return ()
    if self._config.username and self._config.password is not None:
      response = await client.post(
        "login",
        json={
          "username": self._config.username,
          "password": self._config.password.get_secret_value(),
        },
        headers=headers,
      )
      response.raise_for_status()
      login = _LoginResponse.model_validate_json(response.content)
      headers = {**headers, "Authorization": f"Bearer {login.token}"}

    for file_id in files:
      response = await client.post("download", json={"file_id": file_id}, headers=headers)
      if response.status_code == 404:
        continue
      response.raise_for_status()
      download = _DownloadResponse.model_validate_json(response.content)
      if download.link.username is not None or download.link.password is not None:
        continue
      # The signed file URL is fetched without the API key or bearer token.
      content = bytearray()
      async with client.stream("GET", str(download.link), follow_redirects=True) as file:
        if file.status_code == 404:
          continue
        file.raise_for_status()
        async for chunk in file.aiter_bytes():
          content.extend(chunk)
          if len(content) > _MAX_SUBTITLE_BYTES:
            break
      if len(content) > _MAX_SUBTITLE_BYTES:
        continue
      cues = parse_subtitles(bytes(content))
      if not cues:
        continue
      if duration_ms is None:
        return cues
      end_ms = max((cue.end_ms for cue in cues if cue.end_ms is not None), default=None)
      if end_ms is not None and abs(end_ms - duration_ms) <= max(20_000, duration_ms // 5):
        return cues
    return ()
