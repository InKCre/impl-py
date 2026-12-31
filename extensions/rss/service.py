from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import dataclasses
from typing import Literal

import pydantic

from app.persistence.info_base.uow import graph_uow
from app.schemas.job import JobModel
from utils.datetime_ import get_datetimez

from .adapter import FeedParserContext, parse_feed_snapshot
from .http import HTTPFetchOptions, fetch_http_bytes
from .reconcile import (
  FULL_TEXT_RELATION,
  ENCLOSURE_RELATION,
  FeedGraphReconciler,
  ItemMetadata,
)
from .schema import (
  FeedCollectJobConfig,
  FeedFamily,
  FeedSourceConfig,
  FeedSourceState,
  ParsedFeedItem,
)


@dataclasses.dataclass(frozen=True)
class EffectiveRunConfig:
  fetch_full_text: bool
  download_enclosures: bool
  target_storage_id: int

  @classmethod
  def resolve(
    cls, source: FeedSourceConfig, job: FeedCollectJobConfig
  ) -> EffectiveRunConfig:
    def option[T](override: T | None, default: T) -> T:
      return default if override is None else override

    return cls(
      fetch_full_text=option(job.fetch_full_text, source.fetch_full_text),
      download_enclosures=option(job.download_enclosures, source.download_enclosures),
      target_storage_id=option(job.target_storage_id, source.target_storage_id),
    )


async def _item_links(
  item_ids: list[int], page_ends: list[int], relation: str
) -> AsyncIterator[tuple[int, list[int]]]:
  """Batch graph reads only up to the next external request.

  A missing article or a present enclosure can incur network I/O. Even when
  the feed did not predict it, reread later items after that request.
  """
  start = 0
  for stop in (*page_ends, len(item_ids)):
    while start < stop:
      page = item_ids[start : min(start + 128, stop)]
      async with graph_uow() as graph:
        targets = await graph.relations.outgoing_targets(page, relation)
      for item_id in page:
        links = targets[relation].get(item_id, [])
        yield start, links
        start += 1
        if relation == FULL_TEXT_RELATION and len(links) == 1:
          continue
        if relation == ENCLOSURE_RELATION and not links:
          continue
        break


class FeedCollectionService:
  """Execute one bounded collection command for either protocol wrapper."""

  def __init__(self, source_instance_id: int, expected_family: FeedFamily):
    self._source_instance_id = source_instance_id
    self._expected_family = expected_family

  @staticmethod
  def _skip_reason(
    item: ParsedFeedItem,
    source_config: FeedSourceConfig,
    previous_state: FeedSourceState,
  ) -> Literal["unidentified_item_discarded", "unidentified_item_before_watermark"] | None:
    if item.item.identity() is not None:
      return None
    if source_config.unidentified_item_behavior == "discard":
      return "unidentified_item_discarded"
    watermark = previous_state.last_successful_contentful_snapshot_observed_at
    source_time = item.item.source_time()
    if source_time is not None and watermark is not None and source_time <= watermark:
      return "unidentified_item_before_watermark"
    return None

  async def collect(
    self,
    source_config: FeedSourceConfig,
    previous_state: FeedSourceState,
    job: JobModel,
    job_config: FeedCollectJobConfig,
  ) -> FeedSourceState:
    """Collect primary graphs and return state that may advance after success."""
    effective = EffectiveRunConfig.resolve(source_config, job_config)
    request_state = (
      previous_state
      if previous_state.snapshot_configured_url == source_config.feed_url
      else FeedSourceState()
    )
    diagnostics: list[dict[str, object]] = []

    def diagnose(
      scope: Literal["item", "full_text", "enclosure"],
      code: str,
      index: int,
      **details: object,
    ) -> None:
      diagnostics.append({"scope": scope, "code": code, "item_index": index, **details})

    job.state = {
      "family": self._expected_family,
      "feed_url": source_config.feed_url,
      "diagnostics": diagnostics,
    }

    response = await fetch_http_bytes(
      source_config.feed_url,
      options=HTTPFetchOptions.for_source(source_config, source_config.max_feed_bytes),
      etag=request_state.etag,
      last_modified=request_state.last_modified,
    )
    counts = {"created": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    if response.status == 304:
      job.state.update(not_modified=True, items=counts)
      return previous_state.model_copy(
        update={"etag": response.etag, "last_modified": response.last_modified}
      )

    snapshot_observed_at = get_datetimez()
    snapshot = await asyncio.to_thread(
      parse_feed_snapshot,
      response.body,
      FeedParserContext(
        expected_family=self._expected_family,
        source_instance_id=self._source_instance_id,
        configured_url=source_config.feed_url,
        effective_url=response.effective_url,
        response_headers=response.headers,
      ),
    )
    diagnostics.extend(snapshot.diagnostics)
    feed_result = await FeedGraphReconciler.reconcile_feed(snapshot.feed)
    admission_state = (
      previous_state
      if previous_state.snapshot_feed_block_id == feed_result.block_id
      else FeedSourceState()
    )
    summary = {
      "snapshot_observed_at": snapshot_observed_at.isoformat(),
      "feed": dataclasses.asdict(feed_result),
      "items": counts,
    }
    item_ids: list[int] = []
    article_stops: list[int] = []
    enclosure_stops: list[int] = []
    by_digest: dict[str, ItemMetadata] = {}
    for index, parsed_item in enumerate(snapshot.items):
      if reason := self._skip_reason(parsed_item, source_config, admission_state):
        counts["skipped"] += 1
        diagnose("item", reason, index)
        continue
      try:
        result = await FeedGraphReconciler.reconcile_item(
          feed_result.block_id,
          parsed_item.item,
          parsed_item.enclosures,
          by_digest=by_digest,
        )
      except Exception as error:
        diagnose("item", "primary_persistence_failed", index, message=str(error))
        job.state.update(summary)
        raise
      counts[result.action] += 1
      item_ids.append(result.block_id)
      if effective.fetch_full_text and result.action != "unchanged":
        article_stops.append(len(item_ids))
      if effective.download_enclosures and parsed_item.enclosures:
        enclosure_stops.append(len(item_ids))

    del by_digest, snapshot
    enrichment_counts = {
      "full_text_created": 0,
      "full_text_existing": 0,
      "full_text_updated": 0,
      "full_text_unavailable": 0,
      "enclosure_created": 0,
      "enclosure_existing": 0,
      "failed": 0,
    }

    if effective.fetch_full_text:
      from .enrichment import materialize_full_text

      async for index, links in _item_links(item_ids, article_stops, FULL_TEXT_RELATION):
        try:
          if len(links) == 1:
            enrichment_counts["full_text_existing"] += 1
          else:
            article = await materialize_full_text(item_ids[index])
            enrichment_counts[f"full_text_{article.status}"] += 1
        except Exception as error:
          enrichment_counts["failed"] += 1
          diagnose("full_text", "enrichment_failed", index, message=str(error))

    if effective.download_enclosures:
      from .resolver import load_enclosure, materialize_loaded

      async for index, links in _item_links(item_ids, enclosure_stops, ENCLOSURE_RELATION):
        for enclosure_block_id in links:
          try:
            resolver = await load_enclosure(enclosure_block_id)
            if resolver is None:
              continue
            materialized = await materialize_loaded(resolver, effective.target_storage_id)
            enrichment_counts[f"enclosure_{materialized.status}"] += 1
          except Exception as error:
            enrichment_counts["failed"] += 1
            diagnose(
              "enclosure",
              "materialization_failed",
              index,
              enclosure_block_id=enclosure_block_id,
              message=str(error),
            )

    job.state.update(
      summary,
      primary_item_block_ids=item_ids,
      enrichment={**dataclasses.asdict(effective), "results": enrichment_counts},
    )
    return FeedSourceState(
      etag=response.etag,
      last_modified=response.last_modified,
      last_successful_contentful_snapshot_observed_at=snapshot_observed_at,
      snapshot_configured_url=source_config.feed_url,
      snapshot_feed_block_id=feed_result.block_id,
    )


def validate_source_state(value: dict) -> FeedSourceState:
  try:
    return FeedSourceState.model_validate(value)
  except pydantic.ValidationError as error:
    raise ValueError("RSS source state is invalid") from error


__all__ = ["EffectiveRunConfig", "FeedCollectionService", "validate_source_state"]
