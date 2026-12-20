"""Resolve a target identity locally before asking a Source for a single object."""

from urllib.parse import urlsplit

from inkcre_core.context import execution_scope
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.info_base.block import BlockForm

from .linked import ReferenceSource
from .main import SourceManager
from .webpage import fetch_webpage


class UnsupportedReference(ValueError):
  pass


async def collect_reference(url: str, *, source_id: int | None) -> tuple[int, str]:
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

  host = urlsplit(url).hostname or ""
  if host in {"youtu.be", "youtube.com"} or host.endswith(".youtube.com"):
    raise UnsupportedReference("video")
  page = await fetch_webpage(url)
  content = f"{page.title}\n{page.url}\n\n{page.text}"
  async with graph_uow() as uow:
    matches = await uow.blocks.matching_content("core.text.v1", content)
    block = (
      matches[0]
      if matches
      else await uow.blocks.create(BlockForm(resolver="core.text.v1", content=content))
    )
    assert block.id is not None
    return block.id, page.url
