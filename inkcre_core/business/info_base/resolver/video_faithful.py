"""Extract source-faithful text and sampled frames outside graph transactions."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, fields
import json
from typing import TYPE_CHECKING, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

import pydantic

from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.schemas.ai import AudioContentPart, ImageContentPart, JSONValue
from inkcre_core.schemas.info_base.block import BlockID, BlockModel

from .main import ResolverManager
from .subtitle_lookup import OpenSubtitlesLookupConfig, OpenSubtitlesLookupProvider
from .video_media import (
  VideoKeyframe,
  extract_audio_chunks,
  extract_keyframes,
  format_timestamped_ocr,
  format_timestamped_subtitles,
  format_timestamped_transcript,
  parse_subtitles,
)

if TYPE_CHECKING:
  from .video import VideoSolvedContent


LOGGER = get_logger().getChild(__name__)
_MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
_VIDEO_SUFFIXES = (
  ".avi",
  ".m4v",
  ".mkv",
  ".mov",
  ".mp4",
  ".mpeg",
  ".mpg",
  ".ts",
  ".webm",
  ".wmv",
)
_ASR_REQUIREMENT = AIExecutionRequirement(
  "transcription", frozenset({"audio"}), frozenset({"text"})
)
_OCR_REQUIREMENT = AIExecutionRequirement("ocr", frozenset({"image"}), frozenset({"text"}))


VideoTextRole = Literal["subtitle", "transcript", "text"]
VideoChannelSource = Literal[
  "confirmed", "linked_subtitle", "external_lookup", "asr", "ocr"
]
ROLE_SOURCES: dict[VideoTextRole, VideoChannelSource] = {
  "subtitle": "confirmed",
  "transcript": "asr",
  "text": "ocr",
}


class VideoChannelCoverage(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True, strict=True)

  completed_units: int = pydantic.Field(gt=0)
  failed_units: int = pydantic.Field(gt=0)
  total_units: int

  @pydantic.model_validator(mode="after")
  def check_total(self) -> VideoChannelCoverage:
    if self.total_units != self.completed_units + self.failed_units:
      raise ValueError("coverage counts must sum to total_units")
    return self


class VideoChannelRelation(NamedTuple):
  role: VideoTextRole
  source: VideoChannelSource
  complete: bool = True
  coverage: VideoChannelCoverage | None = None
  provenance: dict[str, JSONValue] | None = None

  @property
  def preferred(self) -> bool:
    return self.complete and self.source != "external_lookup"


def video_channel_relation(prefix: str, metadata: dict[str, JSONValue]) -> str:
  payload = {key: value for key, value in metadata.items() if value is not None}
  encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
  return f"{prefix}:{encoded}"


_PROVENANCE_ADAPTER = pydantic.TypeAdapter(dict[str, JSONValue])


def parse_video_channel_relation(content: str) -> VideoChannelRelation | None:
  parts = content.split(":", 3)
  role = next((role for role in ROLE_SOURCES if role == parts[0]), None)
  if role is None:
    return None
  source = ROLE_SOURCES[role]
  if len(parts) == 1:
    return VideoChannelRelation(role, source)
  if len(parts) != 4:
    return None
  _, kind, version, payload = parts
  if version != "v1":
    return None
  try:
    if kind == "partial" and role != "subtitle":
      coverage = VideoChannelCoverage.model_validate_json(payload)
      return VideoChannelRelation(role, source, complete=False, coverage=coverage)
    if role == "subtitle" and kind in {"linked", "external"}:
      provenance = _PROVENANCE_ADAPTER.validate_json(payload)
      if (
        kind == "linked"
        and type(source_block_id := provenance.get("source_block_id")) is int
        and source_block_id > 0
      ):
        return VideoChannelRelation(role, "linked_subtitle", provenance=provenance)
      if (
        kind == "external"
        and isinstance(provenance.get("provider"), str)
        and provenance.get("match_method") in ("moviehash", "title_query")
        and type(external_file_id := provenance.get("external_file_id")) is int
        and external_file_id > 0
      ):
        return VideoChannelRelation(role, "external_lookup", provenance=provenance)
  except pydantic.ValidationError:
    pass
  return None


@dataclass(frozen=True, slots=True)
class ExtractionOutcome:
  text: str
  completed_units: int
  failed_units: int
  total_units: int

  def relation_content(self, role: Literal["transcript", "text"]) -> str:
    if not self.failed_units:
      return role
    return video_channel_relation(
      f"{role}:partial:v1",
      {
        "completed_units": self.completed_units,
        "failed_units": self.failed_units,
        "total_units": self.total_units,
      },
    )


def warn_channel(block_id: BlockID, channel: str, reason: str) -> None:
  LOGGER.warning(
    "resolver.video.channel.unavailable",
    extra={"block": block_id, "channel": channel, "reason": reason},
  )


@contextmanager
def channel_attempt(block_id: BlockID, channel: str) -> Generator[None, None, None]:
  try:
    yield
  except Exception as error:
    # Provider/Storage errors may carry signed URLs or credentials.
    warn_channel(block_id, channel, type(error).__name__)


def _file_name(value: str, suffixes: tuple[str, ...]) -> str | None:
  if len(value) > 4096 or "\n" in value or "\r" in value:
    return None
  try:
    path = urlsplit(value.replace("\\", "/")).path
  except ValueError:
    return None
  name = unquote(path.rsplit("/", 1)[-1])
  return name if name.lower().endswith(suffixes) else None


def _metadata_names(block: BlockModel) -> tuple[str, ...]:
  # Storage pointers stay opaque.
  if block.storage is not None or len(block.content) > 32_768:
    return ()
  try:
    metadata = json.loads(block.content) if block.content.startswith("{") else None
  except (ValueError, RecursionError):
    return ()
  if not isinstance(metadata, dict):
    return ()
  return tuple(
    value.strip()
    for key in ("filename", "file_name", "title", "name")
    if isinstance(value := metadata.get(key), str) and 0 < len(value.strip()) <= 256
  )


def _label_identifier(label: str) -> str:
  # Resolver labels often use the shared "kind <identifier>" presentation.
  _, separator, identifier = label.partition(" <")
  return identifier[:-1] if separator and identifier.endswith(">") else label


def title_hint(video: BlockModel) -> str | None:
  metadata = video.file_metadata
  if metadata is not None and metadata.filename and metadata.filename.strip():
    return metadata.filename.strip()
  filename = _file_name(video.content, _VIDEO_SUFFIXES) if video.storage is None else None
  names = _metadata_names(video)
  return filename or (names[0] if names else None)


def source_version(block: BlockModel) -> str | None:
  return block.updated_at.isoformat() if block.updated_at is not None else None


async def linked_title_hint(block_id: BlockID, title: BlockModel) -> str | None:
  if hint := title_hint(title):
    return hint
  if title.resolver == "core.text.v1" and title.storage is None:
    text = title.content.strip()
    if text and "\n" not in text and "\r" not in text and len(text) <= 256:
      return text
  with channel_attempt(block_id, "title"):
    label = (await ResolverManager.get(title).get_label())[:256]
    identifier = _label_identifier(label).strip()
    if identifier and (identifier != label.strip() or _file_name(label, _VIDEO_SUFFIXES)):
      return identifier
  return None


async def linked_subtitle(block_id: BlockID, subtitle: BlockModel, *, refresh: bool) -> str:
  with channel_attempt(block_id, "graph_subtitle"):
    raw = await ResolverManager.get(subtitle).get_raw_content(refresh=refresh)
    size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
    if size <= _MAX_SUBTITLE_BYTES:
      cues = await asyncio.to_thread(parse_subtitles, raw)
      return format_timestamped_subtitles(cues)
  return ""


async def media_subtitles(
  block_id: BlockID,
  solved: VideoSolvedContent,
  lookup: OpenSubtitlesLookupConfig | None,
  query: str | None,
) -> tuple[str, str] | None:
  if embedded_text := format_timestamped_subtitles(solved.subtitle_cues):
    return embedded_text, "subtitle"
  if lookup is not None:
    with channel_attempt(block_id, "public_subtitle"):
      match = await OpenSubtitlesLookupProvider(lookup).lookup(
        solved.content, query=query, video_duration_ms=solved.duration_ms
      )
      if match is not None and (text := format_timestamped_subtitles(match.cues)):
        provenance = {
          field.name: getattr(match, field.name)
          for field in fields(match)
          if field.name != "cues"
        }
        return text, video_channel_relation("subtitle:external:v1", provenance)
      warn_channel(block_id, "public_subtitle", "no_matched_cues")
  return None


async def transcribe(
  block_id: BlockID, solved: VideoSolvedContent, model: int
) -> ExtractionOutcome:
  with channel_attempt(block_id, "transcript"):
    if not await AIManager.can_execute(model, _ASR_REQUIREMENT):
      warn_channel(block_id, "transcript", "model_unavailable")
      return ExtractionOutcome("", 0, 0, 0)
    chunks = await asyncio.to_thread(extract_audio_chunks, solved.content)
    if not chunks:
      warn_channel(block_id, "transcript", "no_audio_chunks")
    results = []
    for chunk in chunks:
      with channel_attempt(block_id, "transcript_chunk"):
        result = await AIManager.transcribe(
          model, AudioContentPart(data=chunk.data, mime_type=chunk.mime_type)
        )
        results.append((chunk, result))
    return ExtractionOutcome(
      format_timestamped_transcript(results),
      len(results),
      len(chunks) - len(results),
      len(chunks),
    )
  return ExtractionOutcome("", 0, 0, 0)


async def keyframes(
  block_id: BlockID, solved: VideoSolvedContent
) -> tuple[VideoKeyframe, ...] | None:
  with channel_attempt(block_id, "keyframes"):
    frames = await asyncio.to_thread(extract_keyframes, solved.content)
    if not frames:
      warn_channel(block_id, "keyframes", "no_frames")
    return frames
  return None


async def can_recognize_text(block_id: BlockID, model: int) -> bool:
  with channel_attempt(block_id, "ocr"):
    if await AIManager.can_execute(model, _OCR_REQUIREMENT):
      return True
    warn_channel(block_id, "ocr", "model_unavailable")
  return False


async def recognize_text(
  block_id: BlockID, frames: tuple[VideoKeyframe, ...], model: int
) -> ExtractionOutcome:
  slots = asyncio.Semaphore(4)

  async def recognize(frame: VideoKeyframe) -> tuple[int, str] | None:
    with channel_attempt(block_id, "ocr_frame"):
      async with slots:
        result = await AIManager.ocr(
          model, ImageContentPart(data=frame.data, mime_type=frame.mime_type)
        )
      return frame.timestamp_ms, result.text
    return None

  results = await asyncio.gather(*(recognize(frame) for frame in frames))
  recognized = [result for result in results if result is not None]
  return ExtractionOutcome(
    format_timestamped_ocr(recognized),
    len(recognized),
    len(frames) - len(recognized),
    len(frames),
  )


def select_visual_frames(frames: tuple[VideoKeyframe, ...]) -> tuple[VideoKeyframe, ...]:
  if len(frames) <= 6:
    return frames
  return tuple(frames[round(i * (len(frames) - 1) / 5)] for i in range(6))
