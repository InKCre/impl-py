from __future__ import annotations

import copy
import datetime

from pydantic import JsonValue


def _merge_content(target: dict[str, JsonValue], incoming: dict[str, JsonValue]) -> None:
  for key, value in incoming.items():
    current = target.get(key)
    if isinstance(value, dict) and isinstance(current, dict):
      _merge_content(current, value)
    else:
      target[key] = value


def _milliseconds(value: str) -> datetime.datetime:
  parsed = datetime.datetime.fromisoformat(value)
  return parsed.replace(microsecond=parsed.microsecond // 1000 * 1000)


def _mapping(value: JsonValue) -> dict[str, JsonValue]:
  return value if isinstance(value, dict) else {}


def merge_archive_record(
  existing: dict[str, JsonValue], incoming: dict[str, JsonValue]
) -> dict[str, JsonValue]:
  result = copy.deepcopy(existing)
  add_capture(result, copy.deepcopy(incoming))
  return result


def add_capture(result: dict[str, JsonValue], capture: dict[str, JsonValue]) -> None:
  """Fold a fresh, owned capture into a batch, in observation order."""
  counts = capture.pop("counts", None)
  incoming_times = _mapping(capture.pop("countsObservedAt", None))
  _merge_content(result, capture)
  if not isinstance(counts, dict):
    return

  current_counts = _mapping(result.get("counts"))
  current_times = _mapping(result.get("countsObservedAt"))

  for key, value in counts.items():
    observed_at = incoming_times.get(key)
    current_time = current_times.get(key)
    if (
      isinstance(observed_at, str)
      and isinstance(current_time, str)
      and _milliseconds(observed_at) < _milliseconds(current_time)
    ):
      continue
    if key not in current_counts or current_counts[key] != value:
      current_counts[key] = value
      current_times.pop(key, None)
    if isinstance(observed_at, str):
      current_times[key] = observed_at

  if current_counts:
    result["counts"] = current_counts
  if current_times:
    result["countsObservedAt"] = current_times
  else:
    result.pop("countsObservedAt", None)


__all__ = ["add_capture", "merge_archive_record"]
