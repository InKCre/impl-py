from collections.abc import Callable, Iterable


def keyset_page[T, Key](
  rows: list[T], limit: int | None, key: Callable[[T], Key]
) -> tuple[list[T], Key | None]:
  """Use the last included key only when an extra row proves there is another page.

  The caller orders the rows, validates the limit and supplies at least one
  lookahead row when more data exists. None requests all available rows.
  """
  if limit is None or len(rows) <= limit:
    return rows, None
  page = rows[:limit]
  return page, key(page[-1])


def name_page[T](
  items: Iterable[T], limit: int | None, cursor: str | None, key: Callable[[T], str]
) -> tuple[list[T], str | None]:
  """Page an in-memory directory by its exact, ascending string key."""
  rows = sorted((item for item in items if cursor is None or key(item) > cursor), key=key)
  return keyset_page(rows, limit, key)
