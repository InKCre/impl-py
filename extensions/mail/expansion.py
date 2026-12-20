"""Expand a selected issue without contacting IMAP or changing its checkpoint."""

import asyncio
from dataclasses import asdict
from typing import Any
from urllib.parse import urlsplit

from inkcre_core.business.organization.summary import (
  MATERIAL_SUMMARY_RELATION,
  MaterialSourceTooLongError,
  MaterialSourceUnavailableError,
  summarize_material,
)
from inkcre_core.business.source.webpage import Webpage, WebpageError, fetch_webpage
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.persistence.source.uow import source_uow
from inkcre_core.schemas.info_base.block import BlockForm

from .newsletter import NEWSLETTER_HTML_RESOLVER, NEWSLETTER_TEXT_RESOLVER
from .recommendations import Recommendation, discover_recommendations
from .reconcile import EMAIL_RESOLVER, _json, _persisted_id, compact_json
from .schema import NewsletterExpansion


async def _discover(
  source_id: int, issue: int
) -> tuple[list[Recommendation], dict[str, int], dict[int, int]]:
  async with source_uow() as uow:
    source = await uow.sources.get(source_id)
    if source is None or source.block is None:
      raise ValueError("Missing Mail Source")
    graph = uow.graph
    mailboxes = await graph.relations.get_outgoing_many([source.block], content="manages")
    membership = await graph.relations.get_outgoing_many(
      [edge.to_ for edge in mailboxes], to_ids=[issue]
    )
    root = await graph.blocks.get(issue)
    if (
      root is None
      or root.resolver != EMAIL_RESOLVER
      or not any(
        (_json(edge.content) or {}).get("type") == "contains" for edge in membership
      )
    ):
      raise ValueError("Issue is not an archived email of this Mail Source")

    parts = []
    originals: dict[str, int] = {}
    for edge in await graph.relations.get_outgoing_many([issue]):
      meta = _json(edge.content) or {}
      if meta.get("role") == "body":
        parts.append(edge.to_)
      elif meta.get("type") == "recommends" and isinstance(meta.get("url"), str):
        originals[meta["url"]] = edge.to_
    bodies = await graph.blocks.get_many(parts)
    summaries = {
      edge.from_: edge.to_
      for edge in await graph.relations.get_outgoing_many(
        set(originals.values()), content=MATERIAL_SUMMARY_RELATION
      )
    }

  def body(resolver: str) -> str:
    return "\n".join(b.content for b in bodies if b.resolver == resolver)

  html, text = body(NEWSLETTER_HTML_RESOLVER), body(NEWSLETTER_TEXT_RESOLVER)
  if not html and not text:
    raise ValueError("Issue has no newsletter body")
  items = await asyncio.to_thread(discover_recommendations, html=html, text=text)
  return items, originals, summaries


async def _save(issue: int, item: Recommendation, page: Webpage) -> int:
  # Keep the publisher's framing on the edge. Only the destination supplies evidence.
  content = f"{page.title}\n{page.url}\n\n{page.text}"
  relation = compact_json({"type": "recommends", **asdict(item), "final_url": page.url})
  async with graph_uow() as graph:
    existing = await graph.blocks.matching_content("core.text.v1", content)
    block = (
      existing[0]
      if existing
      else await graph.blocks.create(BlockForm(resolver="core.text.v1", content=content))
    )
    block_id = _persisted_id(block)
    await graph.relations.create(issue, block_id, relation)
    return block_id


async def expand_newsletter(
  source_id: int, request: NewsletterExpansion
) -> list[dict[str, Any]]:
  items, originals, summaries = await _discover(source_id, request.issue)
  if request.urls is not None:
    selected = set(request.urls)
    if selected.difference(item.url for item in items):
      raise ValueError("Select only direct URLs discovered in this issue")
    items = [item for item in items if item.url in selected]

  slots = asyncio.Semaphore(3)

  async def process(item: Recommendation) -> dict[str, Any]:
    result: dict[str, Any] = asdict(item)
    original = originals.get(item.url)
    summary = summaries.get(original) if original else None
    if original:
      result["original"] = original
    if summary:
      return dict(result, status="summarized", summary=summary)
    host = urlsplit(item.url).hostname or ""
    if not original and (
      host in {"youtu.be", "youtube.com"} or host.endswith(".youtube.com")
    ):
      return dict(result, status="unsupported", reason="video")
    if request.action == "discover":
      return dict(result, status="collected" if original else "discovered")
    if not original:
      try:
        async with slots:
          page = await fetch_webpage(item.url)
      except WebpageError as exc:
        return dict(result, status="fetch_failed", reason=exc.reason)
      original = await _save(request.issue, item, page)
      result["original"] = original
    if request.summary_model is None:
      return dict(result, status="collected")
    try:
      async with slots:
        summary = await summarize_material(original, model=request.summary_model)
    except MaterialSourceUnavailableError:
      return dict(result, status="summary_failed", reason="no_readable_content")
    except MaterialSourceTooLongError:
      return dict(result, status="summary_failed", reason="source_too_long")
    except Exception as exc:
      return dict(result, status="summary_failed", reason=type(exc).__name__)
    return dict(result, status="summarized", summary=summary)

  async with asyncio.TaskGroup() as group:
    work = [group.create_task(process(item)) for item in items]
  return [task.result() for task in work]
