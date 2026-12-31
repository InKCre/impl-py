"""Select direct references of one Block. No network requests during discovery."""

import asyncio
import json
from itertools import batched
from typing import Any

import pydantic

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.info_base.resolver.references import MaterialReference
from inkcre_core.business.source import materials
from inkcre_core.business.source.webpage import Webpage, WebpageError
from inkcre_core.context import execution_scope
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_read_uow, graph_uow
from inkcre_core.schemas.info_base import BlockModel, row_id
from inkcre_core.schemas.info_base.relation import RelationCreateForm

from ._shared import BehaviorResolver
from .contracts import OrganizationExecutionError
from .reference_policy import CollectionRule

_REFERENCES = pydantic.TypeAdapter(list[MaterialReference])
REFERENCE_PREFIX = '{"type":"material reference",'


async def _select(
  block_id: int, urls: list[str] | None, rule: CollectionRule | None, *, collect: bool
) -> tuple[BlockModel, dict[str, dict[str, object]]]:
  async with graph_read_uow() as uow:
    block = await uow.blocks.get(block_id)
  if (
    block is None
    or (method := ResolverManager.get_method_contract(block.resolver, "read_references"))
    is None
  ):
    raise ValueError("Block does not expose references")
  with execution_scope(method.owner) as active:
    if not active:
      raise ValueError("Inactive Resolver")
    references = _REFERENCES.validate_python(await method.invoke(block, {}))

  candidates: dict[str, MaterialReference] = {}
  for item in references:
    candidates.setdefault(item.url, item)
  if urls is not None:
    if not urls or set(urls).difference(candidates):
      raise ValueError("Select only direct references of this Block")
    candidates = {url: candidates[url] for url in urls}
  if rule is not None:
    selected = [item for item in candidates.values() if rule.accepts(item)]
    candidates = {item.url: item for item in selected[: rule.max_references]}
  elif collect and urls is None:
    candidates = {
      url: item
      for url, item in candidates.items()
      if item.role not in {"inline", "credit", "promotion", "action"}
      and item.kind != "pull_request"
    }
  return block, {
    url: r.model_dump(mode="json", exclude_defaults=True) for url, r in candidates.items()
  }


async def _linked(uow: GraphUnitOfWork, block_id: int) -> dict[str, int]:
  edges = await uow.relations.get_outgoing_many([block_id], content_prefix=REFERENCE_PREFIX)
  # Whole-collection summaries follow the saved links, independent of the query plan.
  return {
    json.loads(edge.content)["url"]: edge.to_block_id for edge in sorted(edges, key=row_id)
  }


async def collected_references(block_id: int) -> dict[str, int]:
  async with graph_read_uow() as uow:
    return await _linked(uow, block_id)


async def _archive(uow: GraphUnitOfWork, urls: set[str]) -> materials.Archive:
  """Only a saved webpage is reusable by URL. Native names may change hands."""
  edges = await uow.relations.find_json_field_many(REFERENCE_PREFIX, "url", urls)
  targets = await uow.blocks.metadata({edge.to_block_id for edge in edges})
  archive: materials.Archive = {}
  for edge in edges:
    data = json.loads(edge.content)
    url = data["url"]
    target = targets.get(edge.to_block_id)
    if target and target.resolver == "core.text.v1":
      archive[url] = target.id, data["final_url"]
    else:
      archive.setdefault(url, None)
  return archive


async def _publish(
  block: BlockModel,
  items: dict[str, dict[str, object]],
  ready: dict[str, materials.Target],
) -> None:
  block_id = row_id(block)
  async with graph_uow() as uow:
    current = await uow.blocks.get(block_id, lock=True)
    if current is None or current.updated_at != block.updated_at:
      raise OrganizationExecutionError(f"Block {block_id} changed during collection")
    linked = await _linked(uow, block_id)
    pages = {}
    targets = {}
    for url, target in ready.items():
      if url in linked:
        continue
      if isinstance(target, Webpage):
        pages[url] = target
      else:
        targets[url] = target
    if pages:
      # Lock before rechecking so two authors can share one original, but not its context.
      await uow.blocks.acquire_transaction_lock(
        {f"organization.reference:{url}" for url in pages}
      )
      for url, original in (await _archive(uow, set(pages))).items():
        if original is not None:
          targets[url] = original
          del pages[url]
      targets.update(await materials.store_webpages(pages, uow))
    links = []
    for url, (original, final_url) in targets.items():
      linked[url] = original
      relation = json.dumps(
        {"type": "material reference", **items[url], "final_url": final_url},
        ensure_ascii=False,
        separators=(",", ":"),
      )
      links.append(
        RelationCreateForm(from_block_id=block_id, to_block_id=original, content=relation)
      )
    for url in ready:
      items[url].update(status="collected", original=linked[url])
    await uow.relations.create_many(links)


async def expand_references(
  block_id: int,
  *,
  collect: bool = False,
  urls: list[str] | None = None,
  source_id: int | None = None,
  rule: CollectionRule | None = None,
) -> list[dict[str, Any]]:
  block, items = await _select(block_id, urls, rule, collect=collect)
  existing = await collected_references(block_id) if items else {}
  missing = []
  for url, item in items.items():
    if url in existing:
      item.update(status="collected", original=existing[url])
    elif collect:
      missing.append(url)
    else:
      item["status"] = "discovered"

  slots = asyncio.Semaphore(3)

  async def resolve(
    url: str, archive: materials.Archive
  ) -> tuple[str, materials.Target | None]:
    async with slots:
      try:
        target = await materials.resolve_reference(
          url, source_id=source_id, archive=archive
        )
        return url, target
      except materials.UnsupportedReference as exc:
        items[url].update(status="unsupported", reason=str(exc))
      except WebpageError as exc:
        items[url].update(status="fetch_failed", reason=exc.reason)
      except Exception as exc:
        items[url].update(status="fetch_failed", reason=type(exc).__name__)
      return url, None

  # Bound buffered page bodies even for an unbounded manual selection.
  for batch in batched(missing, 30):
    async with graph_read_uow() as uow:
      archive = await _archive(uow, set(batch)) if source_id is None else {}
    # Keep request order in the report, but publish before the slowest request finishes.
    async with asyncio.TaskGroup() as group:
      pending = {group.create_task(resolve(url, archive)) for url in batch}
      while pending:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        results = dict(t.result() for t in done)
        ready = {url: target for url in batch if (target := results.get(url)) is not None}
        if ready:
          await _publish(block, items, ready)
  return list(items.values())


class ReferenceExpansionBehaviorResolver(
  BehaviorResolver, rso_type="core.organization.behavior.reference-expansion.v1"
):
  organization_description = (
    "Choose direct references of one Block and link collected originals."
  )

  label = "organization behavior: reference expansion"

  expand_references = staticmethod(expand_references)
