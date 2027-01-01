from pydantic import BaseModel

from inkcre_core.business.info_base.resolver import Resolver, TextProjectionContext
from inkcre_core.business.info_base.resolver.label import format_label
from inkcre_core.business.info_base.files import FILE_RESOLVER
from inkcre_core.persistence.info_base.uow import graph_uow

from inkcre_core.business.info_base.storage.dav import WebDAVError
from .schema import CONTENT_RELATION, REVISION_RESOLVER, FileRevision


class SolvedRevision(BaseModel):
  revision: FileRevision
  content_block_id: int | None


class RevisionResolver(Resolver[SolvedRevision, str], rso_type=REVISION_RESOLVER):
  async def _revision(self, refresh: bool) -> FileRevision:
    return FileRevision.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> SolvedRevision:
    del materialize_missing
    revision = await self._revision(refresh)
    async with graph_uow() as uow:
      links = await uow.relations.get_outgoing_blocks((self.block_id,), CONTENT_RELATION)
      if len(links) > 1 or any(
        block.resolver != FILE_RESOLVER or block.storage is None for _, block in links
      ):
        raise WebDAVError("WebDAV revision has invalid file relations")
      return SolvedRevision(
        revision=revision, content_block_id=links[0][1].id if links else None
      )

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    del context, materialize_missing
    revision = await self._revision(refresh)
    return (
      f"WebDAV 文件：{revision.path}\n原件位置：{revision.url}\nSHA-256：{revision.sha256}"
    )

  async def get_label(self, *, refresh: bool = False) -> str:
    return format_label("WebDAV", (await self._revision(refresh)).path)
