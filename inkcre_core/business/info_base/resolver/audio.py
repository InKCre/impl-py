from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO

import av
from av.audio.stream import AudioStream
from av.container import InputContainer
from av.stream import Disposition, Stream
from av.video.stream import VideoStream
import pydantic

from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.schemas.ai import AudioContentPart

from .contracts import ResolverContentError
from .inspection import (
  ByteContentFacts,
  detect_media_type,
  inspect_bytes,
  lexical_text,
)
from .main import Resolver
from .materialization import materialize_media_text


AUDIO_RESOLVER_CONFIG_KEY = "core.resolver.audio"
AUDIO_RESOLVER_CONFIG_SCHEMA = "core.resolver.audio.config.v1"


class AudioResolverConfig(pydantic.BaseModel, extra="forbid", frozen=True):
  transcript_model: int


_CONFIG = DeploymentConfig(
  AUDIO_RESOLVER_CONFIG_KEY, AUDIO_RESOLVER_CONFIG_SCHEMA, AudioResolverConfig
)


@dataclass(frozen=True, slots=True)
class AudioSolvedContent(ByteContentFacts):
  container: str | None
  codec: str | None
  duration_ms: int | None
  channels: int | None
  sample_rate_hz: int | None
  bitrate_bps: int | None

  async def content_part(self, resolver: Resolver) -> AudioContentPart | None:
    mime_type = self.media_type("audio", self.container)
    if mime_type is None:
      return None
    return AudioContentPart(
      data=self.content, mime_type=mime_type, transfer_url=await resolver.get_transfer_url()
    )

  def lexical_text(self) -> str:
    return self.lexical_facts(
      "audio",
      ("container", self.container),
      ("codec", self.codec),
      ("duration ms", self.duration_ms),
      ("channels", self.channels),
      ("sample rate Hz", self.sample_rate_hz),
      ("bitrate bps", self.bitrate_bps),
    )


def _container_name(format_name: str | None) -> str | None:
  if not format_name:
    return None
  names = format_name.split(",")
  return "mp4" if "mp4" in names else names[0]


def _duration_ms(container: InputContainer, stream: Stream) -> int | None:
  if stream.duration is not None and stream.time_base is not None:
    return round(float(stream.duration * stream.time_base) * 1000)
  if container.duration is not None:
    return round(container.duration / 1000)
  return None


def _primary_stream[T: Stream](streams: Iterable[T]) -> T | None:
  def priority(stream: T) -> int:
    if stream.disposition & Disposition.default:
      return 2
    return 0 if stream.disposition & Disposition.attached_pic else 1

  return max(streams, key=priority, default=None)


@contextmanager
def inspect_stream[T: (AudioStream, VideoStream)](
  content: bytes, kind: type[T]
) -> Generator[tuple[InputContainer, T], None, None]:
  family = "audio" if kind is AudioStream else "video"
  resolver = f"core.{family}.v1"
  try:
    with av.open(BytesIO(content), mode="r") as container:
      stream = _primary_stream(s for s in container.streams if isinstance(s, kind))
      if stream is None:
        raise ResolverContentError(resolver, f"no {family} stream")
      yield container, stream
  except ResolverContentError:
    raise
  except (av.FFmpegError, OSError, ValueError) as error:
    raise ResolverContentError(resolver, f"invalid {family}") from error


def _inspect_audio(content: bytes) -> AudioSolvedContent:
  with inspect_stream(content, AudioStream) as (container, stream):
    codec = stream.codec_context
    return AudioSolvedContent(
      content=content,
      byte_size=len(content),
      detected_media_type=detect_media_type(content),
      container=_container_name(container.format.name),
      codec=codec.name,
      duration_ms=_duration_ms(container, stream),
      channels=codec.channels,
      sample_rate_hz=codec.sample_rate,
      bitrate_bps=stream.bit_rate or container.bit_rate,
    )


class AudioResolver(
  Resolver[AudioSolvedContent, bytes],
  rso_type="core.audio.v1",
):
  materializes_lexical_children = True

  _get_solved_content = inspect_bytes(_inspect_audio)
  get_text = lexical_text

  async def materialize_lexical_children(self, *, refresh: bool = False) -> None:
    if config := await _CONFIG.get():
      await materialize_media_text(
        self, "transcript", config.transcript_model, refresh=refresh
      )

  async def get_label(self, *, refresh: bool = False) -> str:
    del refresh
    return "audio"
