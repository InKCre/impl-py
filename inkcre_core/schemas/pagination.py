"""Stateless search positions. A cursor is never an authorization credential."""

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, Strict


SEARCH_PAGE_SIZE = 100
DEFAULT_SEARCH_LIMIT = 20
DEFAULT_MATCHES_LIMIT = 8
SearchLimit = Annotated[int, Field(ge=1, le=SEARCH_PAGE_SIZE)]
StrictSearchLimit = Annotated[SearchLimit, Strict()]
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
  limit: int
  profile: int | None = None

  def for_profile(self, profile: int) -> "RankWindow":
    if self.profile is not None and self.profile != profile:
      raise InvalidCursor
    return RankWindow(self.scope, self.offset, self.limit, profile)

  @property
  def fetch_size(self) -> int:
    return self.limit + 1

  def cursor_after(self, count: int) -> str:
    cursor = self.scope.encode(self.offset + count)
    return f"{self.profile}/{cursor}" if self.profile is not None else cursor

  def page[T](self, rows: Sequence[T]) -> tuple[Sequence[T], str | None]:
    """Remove the lookahead before projecting results or computing their labels."""
    if len(rows) <= self.limit:
      return rows, None
    return rows[: self.limit], self.cursor_after(self.limit)

  def grouped_page[T](
    self, rows: Sequence[T], key: Callable[[T], object]
  ) -> tuple[Sequence[list[T]], str | None]:
    """The query pages ordered targets before joining their evidence rows."""
    return self.page([list(group) for _, group in groupby(rows, key=key)])


class RankedRequest(BaseModel):
  """Page a deterministic ranking. Page size and preview depth can change."""

  model_config = ConfigDict(extra="forbid", frozen=True)
  cursor: SearchCursor | None = None

  def _ranking(self) -> tuple[int, dict]:
    conditions = self.model_dump(
      mode="json", exclude={"cursor", "matches_limit"}, exclude_none=True
    )
    limit = conditions.pop("limit")
    return limit, conditions

  @property
  def window(self) -> RankWindow:
    """Decode locally, using this request's current cursor and page size.

    Pydantic copies cached properties along with the original fields when
    model_copy updates the request for the next page.
    """
    limit, conditions = self._ranking()
    scope = CursorScope(type(self).__name__, conditions)
    cursor = self.cursor
    profile = None
    if cursor and "/" in cursor:
      prefix, cursor = cursor.split("/", 1)
      if (
        not prefix.isascii()
        or not prefix.isdigit()
        or len(prefix) > 19
        or not hasattr(self, "profile")
      ):
        raise InvalidCursor
      profile = int(prefix)
    return RankWindow(scope, scope.decode(cursor) or 0, limit, profile)
