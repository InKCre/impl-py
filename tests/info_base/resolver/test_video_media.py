"""Synthetic in-memory media exercises native PyAV with no external FFmpeg."""

from fractions import Fraction
from io import BytesIO
from typing import Literal

import av
from PIL import Image
import pytest

from inkcre_core.business.info_base.resolver import video_media
from inkcre_core.business.info_base.resolver.video import _inspect_video
from inkcre_core.business.info_base.resolver.video_media import (
  SubtitleCue,
  extract_audio_chunks,
  extract_keyframes,
  format_timestamped_subtitles,
  format_timestamped_transcript,
  parse_subtitles,
)
from inkcre_core.schemas.ai import TranscriptionResult, TranscriptionSegment


SRT = (
  "1\n00:00:01,250 --> 00:00:02,500\n<i>Hello</i>\n\n"
  "2\n00:00:02,500 --> 00:00:03,250\n<b>Hello</b>\n\n"
  "3\n00:00:03,250 --> 00:00:04,000\n<font color='red'>Bye</font>\n"
)


def _make_video(
  *,
  audio: bool = False,
  audio_start_ms: int = 0,
  colors: tuple[int, ...] = (16, 224, 16),
  highlight_seconds: tuple[int, ...] = (),
  subtitles: str = "",
) -> bytes:
  output = BytesIO()
  fps = 8
  rate = 48_000
  with (
    av.open(output, mode="w", format="matroska") as container,
    av.open(BytesIO((subtitles or SRT).encode()), mode="r", format="srt") as captions,
  ):
    video = container.add_stream("mpeg4", rate=fps)
    video.width = 96
    video.height = 64
    video.pix_fmt = "yuv420p"
    video.codec_context.gop_size = fps
    sound = container.add_stream("pcm_s16le", rate=rate, layout="stereo") if audio else None
    subtitle_in = captions.streams.subtitles[0]
    subtitle_out = container.add_stream_from_template(subtitle_in) if subtitles else None
    for index in range(len(colors) * fps):
      grayscale = colors[index // fps]
      image = Image.new("RGB", (96, 64), (grayscale,) * 3)
      if index // fps in highlight_seconds:
        image.paste((224, 224, 224), (36, 24, 48, 32))
      frame = av.VideoFrame.from_image(image)
      frame.pts = index
      frame.time_base = Fraction(1, fps)
      container.mux(video.encode(frame))
      if sound is not None:
        samples = rate // fps
        audio_frame = av.AudioFrame(format="s16", layout="stereo", samples=samples)
        audio_frame.sample_rate = rate
        audio_frame.pts = audio_start_ms * rate // 1000 + index * samples
        audio_frame.time_base = Fraction(1, rate)
        audio_frame.planes[0].update(b"\x00\x10\x00\x20" * samples)
        container.mux(sound.encode(audio_frame))
    container.mux(video.encode(None))
    if sound is not None:
      container.mux(sound.encode(None))
    if subtitle_out is not None:
      for packet in captions.demux(subtitle_in):
        if packet.pts is not None:
          packet.stream = subtitle_out
          container.mux(packet)
  return output.getvalue()


def test_srt_unicode_dedup_and_timestamps():
  assert parse_subtitles(SRT.encode("utf-16")) == (
    SubtitleCue(1250, 3250, "Hello"),
    SubtitleCue(3250, 4000, "Bye"),
  )
  assert format_timestamped_subtitles(parse_subtitles(SRT)) == "[00:01] Hello\n[00:03] Bye"


def test_webvtt_ignores_notes_and_style_and_preserves_literal_text():
  source = """
WEBVTT - captions

NOTE	preamble
00:00.000 --> 00:01.000
Ignored

STYLE
::cue { color: lime }

ID
01:02.020 --> 01:04.030 align:start position:0%
<v Voice><c.highlight>Welcome</c>
<00:01:03.000><i>&lt;back&gt;</i></v>

01:00:00.100 --> 01:00:04.300
End
"""
  cues = parse_subtitles(source)
  assert cues == (
    SubtitleCue(62_020, 64_030, "Welcome\n<back>"),
    SubtitleCue(3_600_100, 3_604_300, "End"),
  )
  assert format_timestamped_subtitles((*cues, SubtitleCue(None, None, "Plain"))) == (
    "[01:02] Welcome <back>\n[01:00:00] End\nPlain"
  )


@pytest.mark.parametrize("layer_field", ["Layer", "Marked"])
def test_ass_ssa_preserves_commas_and_cleans_overrides(layer_field):
  source = f"""[Script Info]
Title: Demo
[Events]
Format: {layer_field}, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Comment: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,ignored
Dialogue: 0,0:00:08.05,0:00:09.20,Default,,0,0,0,,{{\\an8}}<b>Yes,</b>\\Nnext\\nline
Dialogue: 0,0:00:10.50,0:00:09.20,Default,,0,0,0,,reversed
"""
  assert parse_subtitles(source) == (SubtitleCue(8050, 9200, "Yes,\nnext\nline"),)
  assert parse_subtitles(b"<html>no subtitles</html>") == ()


def test_embedded_media_keeps_legacy_and_structured_subtitles():
  video = _make_video(audio=True, subtitles=SRT)
  solved = _inspect_video(video)
  assert solved.has_audio
  assert solved.subtitles == ("Hello", "Bye")
  assert solved.subtitle_cues == (
    SubtitleCue(1250, 3250, "Hello"),
    SubtitleCue(3250, 4000, "Bye"),
  )
  assert (solved.width, solved.height, solved.frame_rate) == (96, 64, 8)
  silent = _inspect_video(_make_video())
  assert not silent.has_audio
  assert silent.subtitles == silent.subtitle_cues == ()


def test_audio_missing_or_transcoded_as_one_standalone_chunk():
  assert extract_audio_chunks(_make_video()) == ()
  video = _make_video(audio=True, colors=(16, 224))
  (chunk,) = extract_audio_chunks(video)
  assert (chunk.start_ms, chunk.end_ms) == (0, 2000)
  with av.open(BytesIO(chunk.data), mode="r") as container:
    stream = container.streams.audio[0]
    assert stream.codec_context.sample_rate == 16000
    assert stream.codec_context.channels == 1
    expected = "mp3float" if chunk.mime_type == "audio/mpeg" else "pcm_s16le"
    assert stream.codec_context.name == expected
    assert sum(frame.samples for frame in container.decode(stream)) == 32_000


def test_audio_chunk_duration_and_transcript_timeline_with_offset():
  video = _make_video(audio=True, audio_start_ms=500)
  first, second, third = extract_audio_chunks(video, max_chunk_seconds=1)
  assert [(chunk.start_ms, chunk.end_ms) for chunk in (first, second, third)] == [
    (500, 1500),
    (1500, 2500),
    (2500, 3500),
  ]
  transcript = format_timestamped_transcript(
    [
      (first, TranscriptionResult(text="begin")),
      (
        second,
        TranscriptionResult(
          text="middle",
          segments=(
            TranscriptionSegment(start_ms=600, end_ms=800, text="spoken in second chunk"),
          ),
        ),
      ),
      (third, TranscriptionResult(text="  ")),
    ]
  )
  assert transcript == "[00:00] begin\n[00:02] spoken in second chunk"


def test_audio_chunks_limit_actual_encoded_bytes():
  video = _make_video(audio=True)
  chunks = extract_audio_chunks(video, max_chunk_bytes=3500)
  assert len(chunks) >= 4
  assert chunks[0].start_ms == 0
  assert chunks[-1].end_ms == 3000
  for left, right in zip(chunks, chunks[1:]):
    assert left.end_ms == right.start_ms
  for chunk in chunks:
    assert 0 < len(chunk.data) <= 3500
    with av.open(BytesIO(chunk.data), mode="r") as container:
      assert next(container.decode(audio=0)).sample_rate == 16_000


def test_wav_fallback_respects_byte_budget(monkeypatch):
  video = _make_video(audio=True, colors=(16,))
  original = av.Codec

  def codec(name: str, mode: Literal["r", "w"]):
    if name == "libmp3lame":
      raise av.codec.codec.UnknownCodecError(name)
    return original(name, mode)

  monkeypatch.setattr(video_media.av, "Codec", codec)
  chunks = extract_audio_chunks(video, max_chunk_bytes=8044)
  assert [(chunk.start_ms, chunk.end_ms) for chunk in chunks] == [
    (0, 250),
    (250, 500),
    (500, 750),
    (750, 1000),
  ]
  for chunk in chunks:
    assert chunk.mime_type == "audio/wav"
    assert len(chunk.data) == 8044
    with av.open(BytesIO(chunk.data), mode="r") as container:
      assert sum(frame.samples for frame in container.decode(audio=0)) == 4000
  with pytest.raises(ValueError, match="cannot fit"):
    extract_audio_chunks(video, max_chunk_bytes=44)


def test_keyframes_use_time_intervals_jpeg_and_visual_dedup():
  video = _make_video(colors=(12, 12, 210, 212, 12, 12))
  frames = extract_keyframes(video, min_interval_seconds=1, max_dimension=48)
  assert [frame.timestamp_ms for frame in frames] == [0, 2000, 4000]
  for frame in frames:
    assert frame.mime_type == "image/jpeg"
    with Image.open(BytesIO(frame.data)) as image:
      assert image.format == "JPEG"
      assert image.size == (48, 32)
  assert len(extract_keyframes(video, max_frames=1)) == 1
  assert extract_keyframes(video, max_frames=0) == ()


def test_keyframes_keep_a_single_static_frame_across_the_video():
  video = _make_video(colors=(48,) * 12)
  (frame,) = extract_keyframes(video, min_interval_seconds=2)
  assert frame.timestamp_ms == 0


def test_keyframes_keep_local_changes_and_suppress_repeated_views():
  video = _make_video(colors=(48,) * 6, highlight_seconds=(2, 3))
  frames = extract_keyframes(video, min_interval_seconds=1)
  assert [frame.timestamp_ms for frame in frames] == [0, 2000, 4000]


def test_keyframes_budget_covers_a_video_with_frequent_scene_changes():
  video = _make_video(colors=(16, 224) * 10)
  frames = extract_keyframes(video, max_frames=4, min_interval_seconds=1)
  assert [frame.timestamp_ms for frame in frames] == [0, 5000, 10_000, 15_000]
