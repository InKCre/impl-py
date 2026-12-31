from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import cast

import aiohttp
import fastapi
import pytest

from extensions.twitter import media_storage
from extensions.twitter.model import TwitterMedia
from inkcre_core.business.info_base.resolver.inspection import detect_media_type

HIGH = "https://video.twimg.com/ext_tw_video/123/high.mp4"
LOW = "https://video.twimg.com/ext_tw_video/123/low.mp4"
MP4 = b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso6mp41\x00\x00\x00\x08moov"


def test_iso5_identification_requires_a_complete_mp4_compatible_file_type_box():
  assert detect_media_type(MP4) == "video/mp4"
  for invalid in (MP4[:21], MP4.replace(b"mp41", b"avif"), MP4.replace(b"\x18", b"\x10")):
    assert detect_media_type(invalid) != "video/mp4"


@pytest.mark.parametrize("declared", [True, False])
def test_over_limit_variant_falls_back_only_on_size(async_runner, monkeypatch, declared):
  variants = [
    {"url": url, "bitrate": rate, "type": "video/mp4"}
    for url, rate in [(LOW, 1), ("https://example.org/x.mp4", 100), (HIGH, 9), (HIGH, 4)]
  ]
  media = TwitterMedia.model_validate(
    {"type": "video", "id": "123", "url": HIGH, "video": {"variants": variants}}
  )
  urls = media_storage._download_urls(media)
  assert urls == (HIGH, LOW)
  requests = []
  bodies = {HIGH: b"x" * 65, LOW: MP4}
  status = 200

  @asynccontextmanager
  async def get(url, *, allow_redirects):
    assert not allow_redirects
    requests.append(url)
    body = bodies[url]

    async def iter_chunked(size):
      assert not declared or len(body) <= 64
      yield body[:32]
      yield body[32:]

    def raise_for_status():
      raise aiohttp.ClientResponseError(cast(aiohttp.RequestInfo, None), (), status=status)

    yield SimpleNamespace(
      status=status,
      content_length=len(body) if declared else None,
      content=SimpleNamespace(iter_chunked=iter_chunked),
      raise_for_status=raise_for_status,
    )

  @asynccontextmanager
  async def session(*, connector, **kwargs):
    try:
      yield SimpleNamespace(get=get)
    finally:
      await connector.close()

  monkeypatch.setattr(media_storage.aiohttp, "ClientSession", session)
  monkeypatch.setattr(media_storage, "DEFAULT_MAX_RESPONSE_BYTES", 64)

  def fetch():
    return async_runner.run(media_storage._fetch_media(urls, "core.video.v1"))

  assert fetch() == MP4
  assert requests == [HIGH, LOW]
  requests.clear()
  bodies[LOW] = bodies[HIGH]
  with pytest.raises(fastapi.HTTPException) as error:
    fetch()
  assert error.value.status_code == 413
  assert requests == [HIGH, LOW]
  requests.clear()
  status = 403
  with pytest.raises(aiohttp.ClientResponseError) as source:
    fetch()
  assert source.value.status == 403
  assert requests == [HIGH]
