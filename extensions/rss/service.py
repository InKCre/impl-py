from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator
import dataclasses
from typing import Literal

import pydantic

from app.business.info_base.services import BlockService
from app.business.info_base.resolver import ResolverManager
from app.persistence.info_base.uow import graph_uow
from app.schemas.info_base.relation import RelationModel
from app.schemas.job import JobModel
from utils.datetime_ import get_datetimez

from .adapter import FeedParserContext, parse_feed_snapshot
from .http import HTTPFetchOptions, fetch_http_bytes
from .reconcile import FeedGraphReconciler, ItemMetadata, ReconcileResult
from .schema import (
  FeedCollectJobConfig,
  FeedFamily,
  FeedSourceConfig,
  FeedSourceState,
  ParsedFeedItem,
  SolvedFeedItem,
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


async def _next_enclosures(page: list[int]) -> tuple[int, tuple[int, ...]]:
  """Return the number of articles consumed and the last one's download targets."""
  from .resolver import FeedItemResolver

  outgoing: defaultdict[int, list[RelationModel]] = defaultdict(list)
  async with graph_uow() as graph:
    blocks = {b.id: b for b in await graph.blocks.get_many(page)}
    for edge in await graph.relations.get_outgoing_many(page):
      outgoing[edge.from_].append(edge)

  for count, item_id in enumerate(page, 1):
    block = blocks.get(item_id)
    if block is None:
      continue
    # Only the registered inline feed reader is known to need just outgoing edges.
    inline = (
      block.storage is None
      and ResolverManager.RESOLVER_CLS.get(block.resolver) is FeedItemResolver
    )
    resolver = (
      FeedItemResolver(block, tuple(outgoing[item_id]))
      if inline
      else ResolverManager.get(block)
    )
    solved = await resolver.get_solved_content(materialize_missing=False)
    if not isinstance(solved, SolvedFeedItem):
      raise TypeError("feed item resolver returned an unexpected solved value")
    if solved.enclosure_block_ids or not inline:
      return count, solved.enclosure_block_ids
  return len(page), ()


async def _enclosures(
  item_ids: list[int], page_ends: list[int]
) -> AsyncIterator[tuple[int, int]]:
  # The feed only predicts batch boundaries. After any actual download the
  # remaining articles must be read again, even if the feed predicted none.
  start = 0
  for stop in (*page_ends, len(item_ids)):
    while start < stop:
      consumed, targets = await _next_enclosures(item_ids[start : min(start + 128, stop)])
      start += consumed
      for target in targets:
        yield start - 1, target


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
    job.state = {
      "family": self._expected_family,
      "feed_url": source_config.feed_url,
      "diagnostics": diagnostics,
    }

    response = await fetch_http_bytes(
      source_config.feed_url,
      options=HTTPFetchOptions(
        timeout_seconds=source_config.request_timeout_seconds,
        max_response_bytes=source_config.max_feed_bytes,
        user_agent=source_config.user_agent,
      ),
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
    reconciled_items: list[ReconcileResult] = []
    page_ends: list[int] = []
    by_digest: dict[str, ItemMetadata] = {}
    for index, parsed_item in enumerate(snapshot.items):
      if reason := self._skip_reason(parsed_item, source_config, admission_state):
        counts["skipped"] += 1
        diagnostics.append({"scope": "item", "code": reason, "item_index": index})
        continue
      try:
        result = await FeedGraphReconciler.reconcile_item(
          feed_result.block_id,
          parsed_item.item,
          parsed_item.enclosures,
          by_digest=by_digest,
        )
      except Exception as error:
        diagnostics.append(
          {
            "scope": "item",
            "code": "primary_persistence_failed",
            "item_index": index,
            "message": str(error),
          }
        )
        job.state.update(summary)
        raise
      counts[result.action] += 1
      reconciled_items.append(result)
      if effective.download_enclosures and parsed_item.enclosures:
        page_ends.append(len(reconciled_items))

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
      from .enrichment import FullTextEnrichmentService

      for index, result in enumerate(reconciled_items):
        try:
          enriched = await FullTextEnrichmentService.materialize(
            result.block_id,
            refresh=result.alternate_url_changed,
          )
          enrichment_counts[f"full_text_{enriched.status}"] += 1
        except Exception as error:
          enrichment_counts["failed"] += 1
          diagnostics.append(
            {
              "scope": "full_text",
              "code": "enrichment_failed",
              "item_index": index,
              "message": str(error),
            }
          )

    item_ids = [item.block_id for item in reconciled_items]
    if effective.download_enclosures:
      async for index, enclosure_block_id in _enclosures(item_ids, page_ends):
        enclosure_block = await BlockService.get(enclosure_block_id)
        if enclosure_block is None:
          continue
        resolver = ResolverManager.get(enclosure_block)
        try:
          materialized = await resolver.materialize_content(  # type: ignore[attr-defined]
            target_storage_id=effective.target_storage_id
          )
          enrichment_counts[f"enclosure_{materialized.status}"] += 1
        except Exception as error:
          enrichment_counts["failed"] += 1
          diagnostics.append(
            {
              "scope": "enclosure",
              "code": "materialization_failed",
              "item_index": index,
              "enclosure_block_id": enclosure_block_id,
              "message": str(error),
            }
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
