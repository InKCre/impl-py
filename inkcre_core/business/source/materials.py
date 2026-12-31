"""Resolve a target identity locally before asking a Source for a single object."""

from urllib.parse import urlsplit

from inkcre_core.context import execution_scope
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base import BlockForm, row_id

from .linked import ReferenceSource
from .main import SourceManager
from .webpage import Webpage, fetch_webpage


class UnsupportedReference(ValueError):
  pass


REFERENCE_PREFIX = '{"type":"material reference",'

type Original = tuple[int, str]
type Target = Original | Webpage
# A known link without a public copy must not trigger an anonymous fetch.
type Archive = dict[str, Original | None]


async def resolve_reference(
  url: str, *, source_id: int | None, archive: Archive | None = None
) -> Target:
  """Never choose a credentialed account implicitly, even for a recognized URL."""
  if source_id is not None:
    target = await SourceManager.get_source_ins(source_id)
    if not isinstance(target, ReferenceSource) or not target.accepts_reference(url):
      raise UnsupportedReference("source_mismatch")
    with execution_scope(type(target)) as active:
      if not active:
        raise UnsupportedReference("inactive_source")
      known = await target.find_reference(url)
      return (known if known is not None else await target.fetch_reference(url)), url

  for owner in SourceManager.reference_sources(url):
    with execution_scope(owner) as active:
      if active and (known := await owner.find_reference(url)) is not None:
        return known, url

  if archive is not None and url in archive:
    if (page := archive[url]) is None:
      raise UnsupportedReference("unresolved_native_reference")
    return page

  host = urlsplit(url).hostname or ""
  if host in {"youtu.be", "youtube.com"} or host.endswith(".youtube.com"):
    raise UnsupportedReference("video")
  return await fetch_webpage(url)


async def store_webpages(
  pages: dict[str, Webpage], uow: GraphUnitOfWork
) -> dict[str, Original]:
  """Different addresses can redirect to the same content."""
  if not pages:
    return {}
  await uow.blocks.acquire_transaction_lock(
    {f"source.webpage:{page.url}" for page in pages.values()}
  )
  text = {url: f"{page.title}\n{page.url}\n\n{page.text}" for url, page in pages.items()}
  # Only another archived webpage can be reused. A verbatim personal copy is editable.
  matches = await uow.blocks.matching_content("core.text.v1", text.values())
  candidates = {row_id(b): b.content for b in matches if b.storage is None}
  citations = await uow.relations.get_for_endpoints(
    candidates, endpoint="to", content_prefix=REFERENCE_PREFIX
  )
  cited = {edge.to_block_id for edge in citations if edge.from_block_id is not None}
  ids: dict[str, int] = {}
  for key, value in candidates.items():
    if key in cited:
      ids.setdefault(value, key)
  new = dict.fromkeys(value for value in text.values() if value not in ids)
  blocks = await uow.blocks.create_many(
    BlockForm(resolver="core.text.v1", content=s) for s in new
  )
  ids.update({b.content: row_id(b) for b in blocks})
  return {url: (ids[value], pages[url].url) for url, value in text.items()}


async def collect_reference(url: str, *, source_id: int | None) -> tuple[int, str]:
  """A standalone copy has no incoming citation to identify it on a later call."""
  result = await resolve_reference(url, source_id=source_id)
  if not isinstance(result, Webpage):
    return result
  async with graph_uow() as uow:
    return (await store_webpages({url: result}, uow))[url]
