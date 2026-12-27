"""Stateless search positions. A cursor is never an authorization credential."""

import hashlib
import json
from dataclasses import dataclass
from functools import cached_property
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator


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


@dataclass(frozen=True)
class RankWindow:
  scope: CursorScope
  offset: int

  def next_cursor(self, size: int, more: bool) -> str | None:
    return self.scope.encode(self.offset + size) if more else None


class RankedRequest(BaseModel):
  """Page a deterministic ranking. Page size and preview depth can change."""

  model_config = ConfigDict(extra="forbid", frozen=True)
  cursor: SearchCursor | None = None

  def _conditions(self) -> dict:
    return self.model_dump(
      mode="json", exclude={"cursor", "limit", "matches_limit"}, exclude_none=True
    )

  @cached_property
  def window(self) -> RankWindow:
    scope = CursorScope(type(self).__name__, self._conditions())
    return RankWindow(scope, scope.decode(self.cursor) or 0)

  @model_validator(mode="after")
  def _check_cursor(self):
    if self.cursor is not None:
      _ = self.window
    return self
