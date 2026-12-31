"""Bounded, CPU-only reference features. Never fetch URLs from decoder input."""

import hashlib
import io
from dataclasses import dataclass

import av
import numpy as np
from PIL import Image, ImageOps

from inkcre_core.business.info_base.resolver.video_media import extract_keyframes
from inkcre_core.schemas.info_base.main import Vector
from inkcre_core.schemas.media_retrieval import Feature, Region


@dataclass(frozen=True)
class Sample:
  feature: Feature
  jpeg: bytes | None = None


def _unit(values: np.ndarray) -> np.ndarray:
  return values / max(float(np.linalg.norm(values)), 1e-9)


def _shape(gray: Image.Image) -> Vector | None:
  # Crop empty margins, preserve aspect and direction, ignore contrast polarity.
  field = np.asarray(ImageOps.contain(gray, (128, 128)), dtype=float)
  if min(field.shape) < 2:
    return None
  vertical, horizontal = np.gradient(field)
  magnitude = np.hypot(vertical, horizontal)
  y, x = np.where(magnitude > max(5, magnitude.max() * 0.18))
  if len(y) < 2:
    return None
  edge = Image.fromarray(field.astype("uint8")).crop(
    (int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1)
  )
  fitted = np.asarray(ImageOps.contain(edge, (32, 32)), dtype=float)
  top, left = (32 - fitted.shape[0]) // 2, (32 - fitted.shape[1]) // 2
  scaled = np.pad(
    fitted,
    ((top, 32 - fitted.shape[0] - top), (left, 32 - fitted.shape[1] - left)),
    mode="edge",
  )
  dy, dx = np.gradient(scaled)
  strength = np.hypot(dx, dy)
  iy, ix = np.indices(strength.shape)
  orientation = np.rint(np.arctan2(dy, dx) * 8 / np.pi).astype(int) % 8
  cells = (iy // 8 * 4 + ix // 8) * 8 + orientation
  hist = np.bincount(cells.ravel(), weights=strength.ravel(), minlength=128)
  points = np.argwhere(strength > max(3, strength.max() * 0.2))
  if not len(points):
    return None
  grid = np.mgrid[0:32:6j, 0:32:6j].reshape(2, -1).T
  distance = np.min(np.linalg.norm(grid[:, None] - points, axis=2), axis=1)
  return tuple(np.concatenate((_unit(hist), _unit(np.exp(-distance / 4)))).tolist())


def picture(
  data: bytes, kind: str = "image", at_ms: int = 0, region: Region | None = None
) -> Sample:
  with Image.open(io.BytesIO(data)) as source:
    if source.width * source.height > 40_000_000:
      raise ValueError("Image dimensions too large")
    image = ImageOps.exif_transpose(source)
    if region:
      image = image.crop(
        (
          int(region.left * image.width),
          int(region.top * image.height),
          int(np.ceil(region.right * image.width)),
          int(np.ceil(region.bottom * image.height)),
        )
      )
    image.thumbnail((1024, 1024))
    if "A" in image.getbands() or "transparency" in image.info:
      alpha = image.convert("RGBA")
      image = Image.new("RGB", alpha.size, "white")
      image.paste(alpha, mask=alpha.getchannel("A"))
    else:
      image = image.convert("RGB")
    gray = image.convert("L")
    luminance = np.asarray(gray.resize((9, 8)))
    bits = "".join(
      "1" if bit else "0" for bit in (luminance[:, 1:] > luminance[:, :-1]).ravel()
    )
    output = io.BytesIO()
    image.save(output, "JPEG", quality=90)
    descriptor = _shape(gray)
    feature = Feature(
      kind,
      at_ms,
      hashlib.sha256(output.getvalue() if region else data).digest(),
      bits if descriptor else None,
      descriptor,
      state="pending",
    )
    return Sample(feature, output.getvalue())


def _spectrum(data: bytes, at_ms: int) -> Sample | None:
  pcm = np.frombuffer(data, dtype=np.int16)
  if len(pcm) < 512 or not np.any(pcm):
    return None
  frames = pcm[: len(pcm) // 512 * 512].reshape((-1, 512)) * np.hanning(512)
  power = np.abs(np.fft.rfft(frames)[:, 1:]).reshape((-1, 64, 4)).mean(axis=(0, 2))
  return Sample(
    Feature(
      "sound",
      at_ms,
      hashlib.sha256(data).digest(),
      sound=tuple(_unit(np.log1p(power / max(power.max(), 1) * 1000)).tolist()),
    )
  )


def sounds(data: bytes) -> list[Sample]:
  # Restrict containers to self-contained files. No playlist or network protocols.
  samples = []
  with av.open(
    io.BytesIO(data),
    mode="r",
    options={
      "protocol_whitelist": "pipe",
      "format_whitelist": (
        "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mp3,wav,flac,ogg,aac,avi,mpegts"
      ),
    },
  ) as container:
    if not container.streams.audio:
      return []
    resample = av.AudioResampler(format="s16", layout="mono", rate=16000)
    buf = bytearray()
    window = 5 * 16000 * 2
    at_ms = 0
    for original in container.decode(audio=0):
      for chunk in resample.resample(original):
        buf.extend(chunk.to_ndarray().tobytes())
        while len(buf) >= window:
          if sample := _spectrum(bytes(buf[:window]), at_ms):
            samples.append(sample)
          del buf[:window]
          at_ms += 5000
    if tail := _spectrum(bytes(buf), at_ms):
      samples.append(tail)
  return samples


def extract(kind: str, data: bytes) -> list[Sample]:
  if kind in ("image", "cover"):
    return [picture(data, kind)]
  result = [Sample(Feature(kind, 0, hashlib.sha256(data).digest()))]
  if kind == "video":
    result.extend(
      picture(frame.data, "frame", frame.timestamp_ms) for frame in extract_keyframes(data)
    )
  try:
    result.extend(sounds(data))
  except (av.FFmpegError, ValueError):
    result.append(Sample(Feature("sound", 0, b"", state="decode_failed")))
  return result
