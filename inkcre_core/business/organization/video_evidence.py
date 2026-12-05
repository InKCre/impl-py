"""Acquire video evidence without opening a graph transaction."""

import asyncio
from collections.abc import Generator, Iterable
from contextlib import contextmanager
import json
from urllib.parse import unquote, urlsplit

from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.resolver.subtitle_lookup import (
  OpenSubtitlesLookupProvider,
)
from inkcre_core.business.info_base.resolver.video import (
  VIDEO_RESOLVER_CONFIG_KEY,
  VideoResolverConfig,
  VideoSolvedContent,
)
from inkcre_core.business.info_base.resolver.video_media import (
  VideoKeyframe,
  extract_audio_chunks,
  extract_keyframes,
  format_timestamped_ocr,
  format_timestamped_subtitles,
  format_timestamped_transcript,
  parse_subtitles,
)
from inkcre_core.libs.obsrv.main import get_logger
from inkcre_core.schemas.ai import AudioContentPart, ImageContentPart
from inkcre_core.schemas.info_base.block import BlockID, BlockModel
from inkcre_core.schemas.organization_behavior import OpenSubtitlesLookupConfig


LOGGER = get_logger().getChild(__name__)
_SUBTITLE_SUFFIXES = (".srt", ".vtt", ".ass", ".ssa")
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


def warn_channel(block_id: BlockID, channel: str, reason: str) -> None:
  LOGGER.warning(
    "organization.video.evidence.unavailable",
    extra={"block": block_id, "channel": channel, "reason": reason},
  )


@contextmanager
def evidence_attempt(block_id: BlockID, channel: str) -> Generator[None, None, None]:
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
  # Some graph parents own a JSON title or filename. Storage pointers stay opaque.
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


def title_hint(
  video: BlockModel, title_neighbors: Iterable[BlockModel], labels: dict[BlockID, str]
) -> str | None:
  names = _metadata_names(video)
  filename = _file_name(video.content, _VIDEO_SUFFIXES) if video.storage is None else None
  if filename or names:
    return filename or names[0]
  for neighbor in title_neighbors:
    if names := _metadata_names(neighbor):
      return names[0]
    label = labels.get(neighbor.id) if neighbor.id is not None else None
    if label:
      identifier = _label_identifier(label)
      if identifier != label or _file_name(label, _VIDEO_SUFFIXES):
        return identifier
  return None


async def linked_subtitles(
  block_id: BlockID, neighbors: Iterable[BlockModel], labels: dict[BlockID, str]
) -> str:
  for neighbor in neighbors:
    label = labels.get(neighbor.id, "") if neighbor.id is not None else ""
    names = (_label_identifier(label), *_metadata_names(neighbor))
    if neighbor.resolver not in ("core.file.v1", "core.text.v1") and not any(
      _file_name(name, _SUBTITLE_SUFFIXES) for name in names
    ):
      continue
    with evidence_attempt(block_id, "graph_subtitle"):
      raw = await ResolverManager.get(neighbor).get_raw_content()
      if len(raw) <= 5 * 1024 * 1024:
        cues = await asyncio.to_thread(parse_subtitles, raw)
        if cues:
          return format_timestamped_subtitles(cues)
  return ""


async def media_subtitles(
  block_id: BlockID,
  solved: VideoSolvedContent,
  lookup: OpenSubtitlesLookupConfig | None,
  query: str | None,
) -> str:
  if embedded_text := format_timestamped_subtitles(solved.subtitle_cues):
    return embedded_text
  if lookup is not None:
    with evidence_attempt(block_id, "public_subtitle"):
      cues = await OpenSubtitlesLookupProvider(lookup).lookup(
        solved.content, query=query, video_duration_ms=solved.duration_ms
      )
      if text := format_timestamped_subtitles(cues):
        return text
      warn_channel(block_id, "public_subtitle", "no_matched_cues")
  return ""


async def resolver_config() -> VideoResolverConfig | None:
  value = await DeploymentConfigService.get(VIDEO_RESOLVER_CONFIG_KEY)
  return value if isinstance(value, VideoResolverConfig) else None


async def transcribe(
  block_id: BlockID, solved: VideoSolvedContent, model: int | None
) -> str:
  with evidence_attempt(block_id, "transcript"):
    if model is None or not await AIManager.can_execute(model, _ASR_REQUIREMENT):
      warn_channel(block_id, "transcript", "model_unavailable")
      return ""
    chunks = await asyncio.to_thread(extract_audio_chunks, solved.content)
    if not chunks:
      warn_channel(block_id, "transcript", "no_audio_chunks")
    results = []
    for chunk in chunks:
      with evidence_attempt(block_id, "transcript_chunk"):
        result = await AIManager.transcribe(
          model, AudioContentPart(data=chunk.data, mime_type=chunk.mime_type)
        )
        results.append((chunk, result))
    return format_timestamped_transcript(results)
  return ""


async def keyframes(
  block_id: BlockID, solved: VideoSolvedContent
) -> tuple[VideoKeyframe, ...]:
  with evidence_attempt(block_id, "keyframes"):
    frames = await asyncio.to_thread(extract_keyframes, solved.content)
    if not frames:
      warn_channel(block_id, "keyframes", "no_frames")
    return frames
  return ()


async def recognize_text(
  block_id: BlockID, frames: tuple[VideoKeyframe, ...], model: int | None
) -> str:
  if not frames:
    return ""
  with evidence_attempt(block_id, "ocr"):
    if model is None or not await AIManager.can_execute(model, _OCR_REQUIREMENT):
      warn_channel(block_id, "ocr", "model_unavailable")
      return ""
    slots = asyncio.Semaphore(4)

    async def recognize(frame: VideoKeyframe) -> tuple[int, str]:
      with evidence_attempt(block_id, "ocr_frame"):
        async with slots:
          result = await AIManager.ocr(
            model, ImageContentPart(data=frame.data, mime_type=frame.mime_type)
          )
        return frame.timestamp_ms, result.text
      return frame.timestamp_ms, ""

    recognized = await asyncio.gather(*(recognize(frame) for frame in frames))
    return format_timestamped_ocr(recognized)
  return ""


def select_visual_frames(frames: tuple[VideoKeyframe, ...]) -> tuple[VideoKeyframe, ...]:
  if len(frames) <= 6:
    return frames
  return tuple(frames[round(i * (len(frames) - 1) / 5)] for i in range(6))
