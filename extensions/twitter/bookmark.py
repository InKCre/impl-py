import pydantic
import sqlmodel
from inkcre_core.business.source import SourceBase
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.job import JobModel
from .api import TwitterAPI
from .source_writer import persist_bookmarks


class SourceConfig(sqlmodel.SQLModel):
  """Configuration for Twitter Bookmark Source."""

  ...


class CollectConfig(pydantic.BaseModel, extra="forbid"):
  full: bool = False
  result_limit: int = pydantic.Field(default=40, ge=5, le=100)


class BackfillConfig(pydantic.BaseModel, extra="forbid"):
  """Bound one explicit traversal of the current bookmark ordering."""

  skip: int = pydantic.Field(default=0, ge=0, le=10000)
  limit: int = pydantic.Field(default=200, ge=1, le=1000)
  page_size: int = pydantic.Field(default=50, ge=1, le=100)


class Source(SourceBase[SourceConfig, CollectConfig, BackfillConfig]):
  """Twitter Bookmark as Source"""

  API_BASE_URL = "https://api.x.com/2"

  async def collect(self, job: JobModel, config: CollectConfig) -> None:
    """Collect one page, stopping at the last known bookmark unless doing a full scan."""
    page = (job.state or {}).get("page")
    api_client = await TwitterAPI.new()
    response = await api_client.get_bookmarks(page=page, max_results=config.result_limit)
    primary_ids, actor_id = response.primary_post_ids, response.bookmark_user_id
    while True:
      async with source_uow() as uow:
        source = await uow.sources.get(self._id, lock=True)
        if source is None:
          raise ValueError("Twitter Source no longer exists")
        selected = primary_ids
        if not config.full:
          latest_id = str((source.state or {}).get("latest_tweet_id", ""))
          if latest_id in primary_ids:
            selected = primary_ids[: primary_ids.index(latest_id)]
        if not selected or actor_id is not None:
          if selected and actor_id is not None:
            await persist_bookmarks(response.batch, selected, actor_id, uow.graph)
          if not config.full and primary_ids:
            source.state = {
              **(source.state or {}),
              "latest_tweet_id": primary_ids[0],
            }
            await uow.sources.save(source)
          break
      actor_id = await api_client.get_authenticated_user_id()

    if config.full and response.next_page and response.next_page != page:
      job.state = {**(job.state or {}), "page": response.next_page}

  async def backfill(self, job: JobModel, config: BackfillConfig) -> None:
    """Fetch a bounded range without advancing the ordinary collection marker."""
    api_client = await TwitterAPI.new()
    page = None
    scanned = saved = pages = 0
    end = config.skip + config.limit
    cursors: set[str] = set()
    seen: set[str] = set()
    job.state = {"scanned": 0, "saved": 0, "pages": 0, "exhausted": False}

    while scanned < end:
      response = await api_client.get_bookmarks(
        page=page, max_results=min(config.page_size, end - scanned)
      )
      ids = response.primary_post_ids
      if seen.intersection(ids) or len(set(ids)) != len(ids):
        raise ValueError("Bookmark ordering changed during backfill; retry explicitly")
      if response.next_page and response.next_page in cursors:
        raise ValueError("X returned a repeated bookmark pagination token")
      if not ids and response.next_page:
        raise ValueError("X returned an empty bookmark page with a continuation token")
      selected = ids[max(0, config.skip - scanned) : end - scanned]
      if selected:
        actor_id = response.bookmark_user_id or await api_client.get_authenticated_user_id()
        async with source_uow() as uow:
          source = await uow.sources.get(self._id, lock=True)
          if source is None:
            raise ValueError("Twitter Source no longer exists")
          await persist_bookmarks(response.batch, selected, actor_id, uow.graph)
      seen.update(ids)
      scanned += len(ids)
      saved += len(selected)
      pages += 1
      page = response.next_page or None
      job.state = {
        "scanned": scanned,
        "saved": saved,
        "pages": pages,
        "exhausted": page is None,
        "next_page": page,
      }
      if page is None:
        break
      cursors.add(page)
