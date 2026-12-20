"""Subtitle, audio, and frame extraction in-process from video bytes."""

import codecs
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
import html
from io import BytesIO
from itertools import chain
import math
import re
from typing import cast
import wave

import av
from av.audio.stream import AudioStream
from av.container import InputContainer
from av.stream import Disposition
from av.subtitles.subtitle import AssSubtitle
from av.video.stream import VideoStream
from PIL import Image, ImageChops

from inkcre_core.schemas.ai import TranscriptionResult

from .audio import _primary_stream


@dataclass(frozen=True, slots=True)
class SubtitleCue:
  start_ms: int | None
  end_ms: int | None
  text: str


@dataclass(frozen=True, slots=True)
class AudioChunk:
  start_ms: int
  end_ms: int
  data: bytes
  mime_type: str


@dataclass(frozen=True, slots=True)
class VideoKeyframe:
  timestamp_ms: int
  data: bytes
  mime_type: str


_SUBTITLE_TAGS = re.compile(
  r"{\\[^}]*}|</?(?:b|i|u|font|s|strike|c|v|lang|ruby|rt)(?=[\s.>])[^>]*>"
  r"|<\d{2}:\d{2}(?::\d{2})?\.\d{3}>",
  re.IGNORECASE,
)
_TIMESTAMP = re.compile(r"(?:(\d+):)?([0-5]?\d):([0-5]\d)[.,](\d{1,3})")
_AUDIO_RATE = 16_000
_PCM_SAMPLE_BYTES = 2
_MP3_BIT_RATE = 32_000


def _clean_subtitle(text: str) -> str:
  text = html.unescape(_SUBTITLE_TAGS.sub("", text))
  text = text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
  return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _append_cue(cues: list[SubtitleCue], cue: SubtitleCue) -> None:
  if not cue.text:
    return
  if cues and cues[-1].text == cue.text:
    previous = cues[-1]
    ends = (value for value in (previous.end_ms, cue.end_ms) if value is not None)
    cues[-1] = SubtitleCue(previous.start_ms, max(ends, default=None), previous.text)
  else:
    cues.append(cue)


def _parse_timestamp(value: str) -> int | None:
  match = _TIMESTAMP.fullmatch(value.strip())
  if match is None:
    return None
  hours, minutes, seconds, fraction = match.groups()
  return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)) * 1000 + int(
    fraction.ljust(3, "0")
  )


def _timed_cue(start: str, end: str, text: str) -> SubtitleCue | None:
  start_ms, end_ms = _parse_timestamp(start), _parse_timestamp(end)
  if start_ms is None or end_ms is None or end_ms < start_ms:
    return None
  return SubtitleCue(start_ms, end_ms, _clean_subtitle(text))


def _srt_vtt_cues(source: str) -> Iterator[SubtitleCue]:
  for block in re.split(r"\n[ \t]*\n", source):
    lines = block.splitlines()
    if len(lines) < 2:
      continue
    header = lines[0].split(maxsplit=1)
    if not header or header[0] in {"WEBVTT", "NOTE", "STYLE", "REGION"}:
      continue
    # A cue may begin with an SRT index or a WebVTT identifier.
    timing = 0 if "-->" in lines[0] else 1
    if len(lines) <= timing + 1:
      continue
    start, arrow, tail = lines[timing].partition("-->")
    end = tail.split(maxsplit=1)
    if arrow and end and (cue := _timed_cue(start, end[0], "\n".join(lines[timing + 1 :]))):
      yield cue


def _ass_cues(source: str) -> Iterator[SubtitleCue]:
  in_events = False
  fields = "layer start end style name marginl marginr marginv effect text".split()
  for line in source.splitlines():
    line = line.strip()
    if line.startswith("["):
      in_events = line.lower() == "[events]"
    if not in_events:
      continue
    key, _, value = line.partition(":")
    if key.lower() == "format":
      fields = [field.strip().lower() for field in value.split(",")]
    if key.lower() != "dialogue" or fields[-1] != "text":
      continue
    values = value.split(",", maxsplit=len(fields) - 1)
    event = dict(zip(fields, values))
    if cue := _timed_cue(
      event.get("start", ""), event.get("end", ""), event.get("text", "")
    ):
      yield cue


def parse_subtitles(data: str | bytes) -> tuple[SubtitleCue, ...]:
  """Parse SRT, WebVTT, ASS, or SSA text and clean consecutive duplicate cues."""
  if isinstance(data, bytes):
    encoding = (
      "utf-16"
      if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
      else "utf-8-sig"
    )
    data = data.decode(encoding, errors="replace")
  source = data.lstrip("\ufeff \t\r\n").replace("\r\n", "\n").replace("\r", "\n")
  parser = _ass_cues if re.search(r"(?im)^\s*\[events\]\s*$", source) else _srt_vtt_cues
  cues: list[SubtitleCue] = []
  for cue in parser(source):
    _append_cue(cues, cue)
  return tuple(cues)


def extract_embedded_subtitle_cues(container: InputContainer) -> tuple[SubtitleCue, ...]:
  """Read text subtitle packets using the same timeline as audio and video."""
  cues: list[SubtitleCue] = []
  streams = tuple(container.streams.subtitles)
  if not streams:
    return ()
  origin_ms = Fraction(container.start_time or 0, 1000)
  for packet in container.demux(streams):
    if not packet.size:
      continue
    try:
      subtitle = packet.stream.decode2(packet)
    except (av.FFmpegError, OSError, ValueError):
      continue
    if subtitle is None:
      continue
    base_ms = None
    if subtitle.pts != -(1 << 63):
      base_ms = Fraction(subtitle.pts, 1000) - origin_ms
    elif packet.pts is not None and packet.time_base is not None:
      base_ms = packet.pts * packet.time_base * 1000 - origin_ms
    start_ms = (
      max(0, round(base_ms + subtitle.start_display_time)) if base_ms is not None else None
    )
    end_ms = None
    if base_ms is not None and start_ms is not None:
      display_end = subtitle.end_display_time
      if subtitle.start_display_time < display_end < (1 << 32) - 1:
        end_ms = max(start_ms, round(base_ms + display_end))
      elif packet.duration and packet.time_base is not None:
        end_ms = max(start_ms, round(base_ms + packet.duration * packet.time_base * 1000))
    for rect in subtitle.rects:
      if isinstance(rect, AssSubtitle):
        text = _clean_subtitle(
          (rect.dialogue or rect.text).decode("utf-8", errors="replace")
        )
        _append_cue(cues, SubtitleCue(start_ms, end_ms, text))
  return tuple(cues)


def _timestamped_line(start_ms: int | None, text: str) -> str:
  text = " ".join(line.strip() for line in text.strip().splitlines())
  if not text or start_ms is None:
    return text
  minutes, seconds = divmod(start_ms // 1000, 60)
  hours, minutes = divmod(minutes, 60)
  timestamp = f"{minutes:02d}:{seconds:02d}"
  if hours:
    timestamp = f"{hours:02d}:{timestamp}"
  return f"[{timestamp}] {text}"


def format_timestamped_subtitles(cues: Iterable[SubtitleCue]) -> str:
  return "\n".join(
    line for cue in cues if (line := _timestamped_line(cue.start_ms, cue.text))
  )


def format_timestamped_transcript(
  chunks_and_results: Iterable[tuple[AudioChunk, TranscriptionResult]],
) -> str:
  lines: list[str] = []
  for chunk, result in chunks_and_results:
    if result.segments:
      lines.extend(
        _timestamped_line(chunk.start_ms + segment.start_ms, segment.text)
        for segment in result.segments
      )
    else:
      lines.append(_timestamped_line(chunk.start_ms, result.text))
  return "\n".join(filter(None, lines))


def format_timestamped_ocr(frames_and_text: Iterable[tuple[int, str]]) -> str:
  lines: list[str] = []
  previous = ""
  for timestamp_ms, text in frames_and_text:
    text = " ".join(text.split())
    normalized = text.casefold().strip(" .![]()")
    if not normalized or normalized in {
      "no text",
      "no text found",
      "no text detected",
      "no visible text",
      "无文字",
      "未检测到文字",
    }:
      continue
    if text != previous:
      lines.append(_timestamped_line(timestamp_ms, text))
    previous = text
  return "\n".join(lines)


def _pcm_batches(
  container: InputContainer, stream: AudioStream, batch_samples: int
) -> Iterator[tuple[int, bytes]]:
  resampler = av.AudioResampler(format="s16", layout="mono", rate=_AUDIO_RATE)
  origin = Fraction((container.start_time or 0) * _AUDIO_RATE, av.time_base)
  batch_bytes = batch_samples * _PCM_SAMPLE_BYTES
  buffer = bytearray()
  start = 0
  initialized = False
  for frame in chain(container.decode(stream), (None,)):
    for pcm in resampler.resample(frame):
      next_sample = start + len(buffer) // _PCM_SAMPLE_BYTES
      if pcm.pts is not None and pcm.time_base is not None:
        position = max(0, round(pcm.pts * pcm.time_base * _AUDIO_RATE - origin))
        # Ignore millisecond container time-base rounding. Preserve actual gaps.
        if not initialized or position > next_sample + _AUDIO_RATE // 1000:
          if buffer:
            yield start, bytes(buffer)
            buffer.clear()
          start = position
      initialized = True
      plane = memoryview(pcm.planes[0])[: pcm.samples * _PCM_SAMPLE_BYTES]
      while plane:
        take = batch_bytes - len(buffer)
        buffer.extend(plane[:take])
        plane = plane[take:]
        if len(buffer) == batch_bytes:
          yield start, bytes(buffer)
          buffer.clear()
          start += batch_samples
  if buffer:
    yield start, bytes(buffer)


def _encode_audio(pcm: bytes, *, mp3: bool) -> bytes:
  output = BytesIO()
  if not mp3:
    with wave.open(output, "wb") as wav:
      wav.setparams((1, _PCM_SAMPLE_BYTES, _AUDIO_RATE, 0, "NONE", "not compressed"))
      wav.writeframes(pcm)
    return output.getvalue()

  frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // _PCM_SAMPLE_BYTES)
  frame.sample_rate = _AUDIO_RATE
  frame.planes[0].update(pcm)
  with av.open(output, mode="w", format="mp3") as container:
    stream = container.add_stream("libmp3lame", rate=_AUDIO_RATE, layout="mono")
    stream.bit_rate = _MP3_BIT_RATE
    container.mux(stream.encode(frame))
    container.mux(stream.encode(None))
  return output.getvalue()


def _bounded_audio_chunks(
  pcm: bytes, start: int, *, mp3: bool, max_bytes: int
) -> Iterator[AudioChunk]:
  data = _encode_audio(pcm, mp3=mp3)
  samples = len(pcm) // _PCM_SAMPLE_BYTES
  if len(data) <= max_bytes:
    yield AudioChunk(
      start_ms=round(Fraction(start * 1000, _AUDIO_RATE)),
      end_ms=round(Fraction((start + samples) * 1000, _AUDIO_RATE)),
      data=data,
      mime_type="audio/mpeg" if mp3 else "audio/wav",
    )
  elif samples > 1:
    half = samples // 2
    split = half * _PCM_SAMPLE_BYTES
    yield from _bounded_audio_chunks(pcm[:split], start, mp3=mp3, max_bytes=max_bytes)
    yield from _bounded_audio_chunks(
      pcm[split:], start + half, mp3=mp3, max_bytes=max_bytes
    )
  else:
    raise ValueError("max_chunk_bytes cannot fit a standalone audio chunk")


def extract_audio_chunks(
  video_bytes: bytes,
  *,
  max_chunk_seconds: int = 240,
  max_chunk_bytes: int = 5 * 1024 * 1024,
) -> tuple[AudioChunk, ...]:
  """Transcode the primary audio stream to standalone mono 16 kHz chunks."""
  if max_chunk_seconds <= 0 or max_chunk_bytes <= 0:
    raise ValueError("Audio chunk limits must be positive")
  with av.open(BytesIO(video_bytes), mode="r") as container:
    stream = _primary_stream(container.streams.audio)
    if stream is None:
      return ()
    try:
      av.Codec("libmp3lame", "w")
    except av.codec.codec.UnknownCodecError:
      mp3 = False
    else:
      mp3 = True
    if mp3:
      # Reserve space for the muxer header and encoder padding, then check encoded sizes.
      payload = max_chunk_bytes - min(1024, max_chunk_bytes // 2)
      byte_limited_samples = payload * 8 * _AUDIO_RATE // _MP3_BIT_RATE
    else:
      byte_limited_samples = (max_chunk_bytes - 44) // _PCM_SAMPLE_BYTES
    batch_samples = min(max_chunk_seconds * _AUDIO_RATE, byte_limited_samples)
    if batch_samples <= 0:
      raise ValueError("max_chunk_bytes cannot fit a standalone audio chunk")
    return tuple(
      chunk
      for start, pcm in _pcm_batches(container, stream, batch_samples)
      for chunk in _bounded_audio_chunks(pcm, start, mp3=mp3, max_bytes=max_chunk_bytes)
    )


def _sample_video_frames(
  container: InputContainer, stream: VideoStream, interval: float
) -> Iterator[tuple[int, av.VideoFrame]]:
  origin = (container.start_time or 0) / av.time_base
  target = 0.0
  rate = stream.average_rate or stream.base_rate
  period = 1 / float(rate) if rate else None
  last_time = None
  frames = container.decode(stream)
  seek = container.duration is not None and interval >= 1
  while True:
    for frame in frames:
      if frame.time is None:
        seek = False
        if last_time is None:
          timestamp = 0.0
        elif period is not None:
          timestamp = last_time + period
        else:
          continue
      else:
        timestamp = max(0, frame.time - origin)
      last_time = timestamp
      if timestamp >= target:
        break
    else:
      return
    yield round(timestamp * 1000), frame
    target = timestamp + interval
    if seek:
      try:
        container.seek(round((origin + target) * av.time_base), backward=True)
      except av.FFmpegError:
        seek = False
      else:
        frames = container.decode(stream)


def extract_keyframes(
  video_bytes: bytes,
  *,
  max_frames: int = 24,
  min_interval_seconds: float = 2.0,
  max_dimension: int = 1024,
  diff_threshold: float = 0.08,
) -> tuple[VideoKeyframe, ...]:
  """Sample visually distinct frames across the clip and encode them as JPEG."""
  if max_frames < 0 or max_dimension <= 0:
    raise ValueError("Invalid frame count or dimension")
  if not math.isfinite(min_interval_seconds) or min_interval_seconds < 0:
    raise ValueError("min_interval_seconds must be finite and non-negative")
  if not 0 <= diff_threshold <= 1:
    raise ValueError("diff_threshold must be between 0 and 1")
  if not max_frames:
    return ()
  kept: list[VideoKeyframe] = []
  previous = None
  with av.open(BytesIO(video_bytes), mode="r") as container:
    stream = _primary_stream(
      tuple(
        s for s in container.streams.video if not s.disposition & Disposition.attached_pic
      )
    )
    if stream is None:
      return ()
    duration = (
      float(stream.duration * stream.time_base)
      if stream.duration is not None and stream.time_base is not None
      else (container.duration or 0) / av.time_base
    )
    # Spread the frame budget across the video even when every sample differs.
    interval = max(min_interval_seconds, duration / max_frames)
    for timestamp_ms, frame in _sample_video_frames(container, stream, interval):
      image = frame.to_image()
      thumb = image.resize((64, 64), Image.Resampling.BILINEAR).convert("L")
      if previous is not None:
        # Average the difference in 8-by-8 pixel tiles so the background does not
        # drown out local changes, while individual changed pixels are smoothed out.
        difference = ImageChops.difference(previous, thumb)
        tiles = difference.resize((8, 8), Image.Resampling.BOX)
        _, strongest_tile = cast(tuple[int, int], tiles.getextrema())
        if strongest_tile == 0 or strongest_tile / 255 < diff_threshold:
          continue
      previous = thumb
      image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
      output = BytesIO()
      image.save(output, format="JPEG", quality=85)
      kept.append(VideoKeyframe(timestamp_ms, output.getvalue(), "image/jpeg"))
      if len(kept) == max_frames:
        break
  return tuple(kept)
