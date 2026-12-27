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
      target[key] = copy.deepcopy(value)


def _milliseconds(value: str) -> datetime.datetime:
  parsed = datetime.datetime.fromisoformat(value)
  return parsed.replace(microsecond=parsed.microsecond // 1000 * 1000)


def _mapping(value: JsonValue) -> dict[str, JsonValue]:
  return value if isinstance(value, dict) else {}


def merge_archive_record(
  existing: dict[str, JsonValue], incoming: dict[str, JsonValue]
) -> dict[str, JsonValue]:
  result = copy.deepcopy(existing)
  _merge_content(
    result,
    {
      key: value
      for key, value in incoming.items()
      if key not in {"counts", "countsObservedAt"}
    },
  )
  counts = incoming.get("counts")
  if not isinstance(counts, dict):
    return result

  current_counts = _mapping(result.get("counts"))
  current_times = _mapping(result.get("countsObservedAt"))
  incoming_times = _mapping(incoming.get("countsObservedAt"))

  for key, value in counts.items():
    observed_at = incoming_times.get(key)
    current_time = current_times.get(key)
    if (
      isinstance(observed_at, str)
      and isinstance(current_time, str)
      and _milliseconds(observed_at) < _milliseconds(current_time)
    ):
      continue
    count_changed = key not in current_counts or current_counts[key] != value
    if count_changed:
      current_counts[key] = copy.deepcopy(value)
    if isinstance(observed_at, str):
      current_times[key] = observed_at
    elif count_changed:
      current_times.pop(key, None)

  if current_counts:
    result["counts"] = current_counts
  if current_times:
    result["countsObservedAt"] = current_times
  else:
    result.pop("countsObservedAt", None)
  return result


__all__ = ["merge_archive_record"]
