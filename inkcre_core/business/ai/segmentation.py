"""Bound input on Unicode character boundaries, preserving source offsets."""

from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class Passage:
  start: int
  end: int
  text: str


def passages(text: str, max_bytes: int) -> Iterator[Passage]:
  if max_bytes < 4:
    raise ValueError("A passage must fit at least one UTF-8 character")
  start = 0
  while start < len(text):
    end = start
    size = 0
    boundary = None
    while end < len(text):
      char = text[end]
      size += len(char.encode())
      if size > max_bytes:
        break
      end += 1
      if (
        char == "\n"
        or char in "。！？"
        or (char in ".?!" and end < len(text) and text[end].isspace())
      ):
        boundary = end
    if end < len(text) and boundary is not None:
      end = boundary
    if text[start:end].strip():
      yield Passage(start, end, text[start:end])
    start = end
