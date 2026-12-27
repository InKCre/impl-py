"""Real video inputs for the credentialed video organization journeys."""

from fractions import Fraction
import hashlib
from collections.abc import Iterable
from pathlib import Path

import av
from av.stream import Stream
import httpx
from PIL import Image, ImageDraw, ImageFont

from inkcre_core.business.info_base.resolver.video_media import SubtitleCue, parse_subtitles
from tests.lexical_retrieval.acceptance.prepare_media_assets import prepare_assets


ASSET_DIRECTORY = Path(__file__).parent / ".assets"
SINTEL_URL = "https://archive.org/download/Sintel/sintel-2048-stereo_512kb.mp4"
SINTEL_SHA256 = "93df4e31869e879354a5055a8549fb9335df0f5f73f4963c9bf0db2c888bb704"
SLIDE_TOPICS = (
  ("Orbital telemetry", "Collect sensor readings"),
  ("Packet validation", "Verify checksum and sequence"),
  ("Ground station handoff", "Forward verified telemetry"),
)
CAPTURE_TOPICS = (("Desktop notes", "Wednesday meeting checklist"),)


def _nasa_without_subtitles(
  source_path: Path, target: Path, *, audio: bool, copies: int
) -> None:
  types = {"video", "audio"} if audio else {"video"}
  mapped: dict[int, Stream] = {}
  with av.open(str(target), "w") as output:
    for index in range(copies):
      with av.open(str(source_path)) as source:
        streams = tuple(stream for stream in source.streams if stream.type in types)
        if index == 0:
          mapped = {
            stream.index: output.add_stream_from_template(stream) for stream in streams
          }
        # Clear the source's final interleaved packets before starting the next copy.
        assert source.duration is not None
        offset = Fraction(index * (source.duration + av.time_base), av.time_base)
        for packet in source.demux(streams):
          if packet.dts is None or packet.time_base is None:
            continue
          shift = round(offset / packet.time_base)
          packet.dts += shift
          if packet.pts is not None:
            packet.pts += shift
          packet.stream = mapped[packet.stream.index]
          output.mux(packet)


def nasa_assets(directory: Path) -> tuple[Path, Path, Path, bytes]:
  assets = prepare_assets()
  embedded = assets / "nasa-gpm-subtitled.mkv"
  spoken = directory / "nasa-spoken.mkv"
  large = directory / "nasa-linked.mkv"
  _nasa_without_subtitles(embedded, spoken, audio=True, copies=4)
  _nasa_without_subtitles(embedded, large, audio=False, copies=3)
  cues = parse_subtitles((assets / "nasa-gpm.vtt").read_bytes())

  return embedded, spoken, large, srt_bytes(cues) + b"\n"


def srt_bytes(cues: Iterable[SubtitleCue]) -> bytes:
  def srt_time(milliseconds: int) -> str:
    seconds, millis = divmod(milliseconds, 1000)
    minutes, second = divmod(seconds, 60)
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}:{second:02},{millis:03}"

  subtitles = []
  for index, cue in enumerate(cues, start=1):
    assert cue.start_ms is not None and cue.end_ms is not None
    subtitles.append(
      f"{index}\n{srt_time(cue.start_ms)} --> {srt_time(cue.end_ms)}\n{cue.text}"
    )
  return "\n\n".join(subtitles).encode()


def render_slides(
  path: Path,
  topics: tuple[tuple[str, str], ...] = SLIDE_TOPICS,
  *,
  seconds_per_slide: int = 3,
  rate: int = 12,
  gop_size: int = 1,
) -> Path:
  """Render repeated frames with distinct slide layouts and readable text."""
  with av.open(str(path), "w") as output:
    # Default gop_size=1 keeps short captures large enough to send a genuine
    # moviehash to OpenSubtitles; longer lecture fixtures use lower fps / larger GOP.
    stream = output.add_stream(
      "libx264", rate=rate, options={"g": str(gop_size), "crf": "16"}
    )
    stream.width, stream.height, stream.pix_fmt = 960, 540, "yuv420p"
    for index, (title, detail) in enumerate(topics):
      background, foreground = (("#122137", "white"), ("#ece8d9", "black"))[index % 2]
      image = Image.new("RGB", (stream.width, stream.height), background)
      draw = ImageDraw.Draw(image)
      draw.rectangle((42, 80, 918, 460), outline=foreground, width=5)
      draw.text((80, 150), title, font=ImageFont.load_default(size=62), fill=foreground)
      draw.text((80, 270), detail, font=ImageFont.load_default(size=43), fill=foreground)
      frame = av.VideoFrame.from_image(image)
      for _ in range(seconds_per_slide * rate):
        for packet in stream.encode(frame):
          output.mux(packet)
    for packet in stream.encode(None):
      output.mux(packet)
  return path


def sintel_asset() -> Path:
  """Download the pinned full Blender Foundation film, with no subtitle track."""
  ASSET_DIRECTORY.mkdir(parents=True, exist_ok=True)
  path = ASSET_DIRECTORY / "sintel-source.mp4"
  if path.is_file():
    with path.open("rb") as cached:
      if hashlib.file_digest(cached, "sha256").hexdigest() == SINTEL_SHA256:
        return path
  temporary = path.with_suffix(".part")
  try:
    with (
      httpx.stream("GET", SINTEL_URL, follow_redirects=True, timeout=90) as response,
      temporary.open("wb") as target,
    ):
      response.raise_for_status()
      checksum = hashlib.sha256()
      for chunk in response.iter_bytes(1024 * 1024):
        target.write(chunk)
        checksum.update(chunk)
    assert checksum.hexdigest() == SINTEL_SHA256, "Sintel asset digest changed"
    temporary.replace(path)
  finally:
    temporary.unlink(missing_ok=True)
  return path
