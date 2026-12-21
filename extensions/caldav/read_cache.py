"""Process-local DAV snapshots. Both the byte and entry budgets are per cache."""

from collections import OrderedDict
from dataclasses import dataclass
from sys import getsizeof
from threading import Lock


@dataclass(slots=True)
class DAVText:
  text: str
  component_name: str | None = None


class DAVTextCache:
  def __init__(self, *, max_bytes: int, max_entries: int):
    self._lock = Lock()
    self._entries: OrderedDict[str, tuple[DAVText, int]] = OrderedDict()
    self._size = 0
    self.max_bytes = max_bytes
    self.max_entries = max_entries

  def get(self, key: str) -> DAVText | None:
    with self._lock:
      entry = self._entries.get(key)
      if entry is None:
        return None
      self._entries.move_to_end(key)
      return entry[0]

  def remember(self, key: str, value: DAVText) -> None:
    size = getsizeof(key) + getsizeof(value)
    # Only fixed component names are remembered after the first parse.
    size += getsizeof(value.text) + 64
    if size > self.max_bytes:
      return
    with self._lock:
      if key in self._entries:
        self._entries.move_to_end(key)
        return
      self._entries[key] = value, size
      self._size += size
      while self._size > self.max_bytes or len(self._entries) > self.max_entries:
        _, (_, evicted_size) = self._entries.popitem(last=False)
        self._size -= evicted_size
