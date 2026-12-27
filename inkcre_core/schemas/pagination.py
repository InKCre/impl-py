"""Stateless search positions. A cursor is never an authorization credential."""

import hashlib
import json
from typing import Annotated

from pydantic import Field


SEARCH_PAGE_SIZE = 100
SearchCursor = Annotated[str, Field(min_length=1, max_length=2048)]


class InvalidCursor(ValueError):
  def __init__(self) -> None:
    super().__init__("Invalid or stale cursor. Restart the search with the original scope.")


class CursorScope:
  """Bind a position to its query without echoing search text or account details."""

  def __init__(self, kind: str, *conditions: object) -> None:
    self._scope = json.dumps([kind, *conditions], sort_keys=True).encode()

  def encode(self, position: int) -> str:
    key = f"{position:016x}"
    checksum = hashlib.sha256(self._scope + key.encode()).hexdigest()
    return f"{key}.{checksum}"

  def decode(self, cursor: str | None) -> int | None:
    if cursor is None:
      return None
    try:
      position = int(cursor[:16], 16)
    except ValueError as error:
      raise InvalidCursor from error
    if not 0 < position < 2**63 or cursor != self.encode(position):
      raise InvalidCursor
    return position
