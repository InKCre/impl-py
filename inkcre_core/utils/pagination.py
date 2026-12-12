from collections.abc import Callable, Iterable


def name_page[T](
  items: Iterable[T], limit: int | None, cursor: str | None, key: Callable[[T], str]
) -> tuple[list[T], str | None]:
  """Page an in-memory directory by its exact, ascending string key."""
  rows = sorted((item for item in items if cursor is None or key(item) > cursor), key=key)
  if limit is None or len(rows) <= limit:
    return rows, None
  page = rows[:limit]
  return page, key(page[-1])
