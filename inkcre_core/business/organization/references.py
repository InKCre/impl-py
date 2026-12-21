"""Select direct references of one Block. No network requests during discovery."""

import asyncio
import json
from typing import Any

import pydantic

from inkcre_core.business.info_base.resolver import Resolver, ResolverManager
from inkcre_core.business.info_base.resolver.contracts import TextProjectionContext
from inkcre_core.business.info_base.resolver.references import MaterialReference
from inkcre_core.business.source.materials import UnsupportedReference, collect_reference
from inkcre_core.business.source.webpage import WebpageError
from inkcre_core.context import execution_scope
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.organization_behavior import CandidateWriteResult

from ._shared import fetchsert_relation, record_candidate
from .reference_policy import CollectionRule

_REFERENCES = pydantic.TypeAdapter(list[MaterialReference])
REFERENCE_PREFIX = '{"type":"material reference",'


async def _read(block_id: int) -> list[MaterialReference]:
  async with graph_uow() as uow:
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
    return _REFERENCES.validate_python(await method.invoke(block, {}))


async def collected_references(block_id: int) -> dict[str, int]:
  async with graph_uow() as uow:
    edges = await uow.relations.get_outgoing_many(
      [block_id], content_prefix=REFERENCE_PREFIX
    )
  return {json.loads(edge.content)["url"]: edge.to_block_id for edge in edges}


async def _shared_originals(urls: set[str]) -> dict[str, tuple[int, str]]:
  """Reuse a previously resolved URL without copying another author's context."""
  async with graph_uow() as uow:
    edges = await uow.relations.find_json_field_many(REFERENCE_PREFIX, "url", urls)
  result = {}
  for edge in edges:
    data = json.loads(edge.content)
    result[data["url"]] = edge.to_block_id, data["final_url"]
  return result


async def expand_references(
  block_id: int,
  *,
  collect: bool = False,
  urls: list[str] | None = None,
  source_id: int | None = None,
  rule: CollectionRule | None = None,
) -> list[dict[str, Any]]:
  candidates: dict[str, MaterialReference] = {}
  for item in await _read(block_id):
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
  if not candidates:
    return []
  existing = await collected_references(block_id)
  missing = candidates.keys() - existing.keys()
  shared = (
    await _shared_originals(missing) if collect and missing and source_id is None else {}
  )
  slots = asyncio.Semaphore(3)

  async def process(item: MaterialReference) -> dict[str, Any]:
    data = item.model_dump(mode="json", exclude_defaults=True)
    if item.url in existing:
      return dict(data, status="collected", original=existing[item.url])
    if not collect:
      return dict(data, status="discovered")
    async with slots:
      try:
        original, final_url = shared.get(item.url) or await collect_reference(
          item.url, source_id=source_id
        )
      except UnsupportedReference as exc:
        return dict(data, status="unsupported", reason=str(exc))
      except WebpageError as exc:
        return dict(data, status="fetch_failed", reason=exc.reason)
      except Exception as exc:
        return dict(data, status="fetch_failed", reason=type(exc).__name__)
      relation = json.dumps(
        {"type": "material reference", **data, "final_url": final_url},
        ensure_ascii=False,
        separators=(",", ":"),
      )
      async with graph_uow() as uow:
        await fetchsert_relation(block_id, original, relation, uow)
      return dict(data, status="collected", original=original)

  return list(await asyncio.gather(*(process(item) for item in candidates.values())))


class ReferenceExpansionBehaviorResolver(
  Resolver[str, str], rso_type="core.organization.behavior.reference-expansion.v1"
):
  organization_description = (
    "Choose direct references of one Block and link collected originals."
  )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    return self.organization_description

  async def get_label(self, *, refresh: bool = False) -> str:
    return "organization behavior: reference expansion"

  @classmethod
  async def record_candidate(cls, block_id: int) -> CandidateWriteResult:
    return await record_candidate(cls.__rsotype__, block_id)

  expand_references = staticmethod(expand_references)
