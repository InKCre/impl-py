from pathlib import PurePosixPath
from typing import ClassVar

from app.business.info_base.resolver import Resolver, ResolverManager, TextProjectionContext
from app.business.info_base.resolver.label import format_label
from app.business.info_base.services import BlockService

from .schema import FILE_RESOLVER, FILE_RESOLVER_V2, FileMetadata, SolvedFile, file_location


class LocalFileResolver(Resolver[SolvedFile, str], rso_type=FILE_RESOLVER):
  body_resolvers: ClassVar[tuple[str, ...]] = ("core.text.v1",)

  async def _metadata(self, refresh: bool) -> FileMetadata:
    return FileMetadata.model_validate_json(await self.get_raw_content(refresh=refresh))

  async def _get_solved_content(
    self, *, refresh: bool = False, materialize_missing: bool = True
  ) -> SolvedFile:
    metadata = await self._metadata(refresh)
    relations = await self.get_relations(
      include_in=False, include_out=True, refresh=refresh
    )
    bodies = [item for item in relations if item.content == "body"]
    if len(bodies) > 1 or (metadata.revision is not None and not bodies):
      raise ValueError("文件资料的正文关系无效")
    if not bodies:
      return SolvedFile(metadata=metadata, body_id=None, text=None)
    block = await BlockService.get(bodies[0].to_)
    if (
      block is None
      or block.resolver not in self.body_resolvers
      or block.storage is not None
    ):
      raise ValueError("文件正文不存在或类型不符")
    return SolvedFile(
      metadata=metadata,
      body_id=block.id,
      text=(
        block.content
        if block.resolver == "core.text.v1"
        else await ResolverManager.get(block).get_text(
          refresh=refresh, materialize_missing=materialize_missing
        )
      ),
    )

  async def lexical_fields(self, *, materialize_missing: bool) -> tuple[str, str]:
    metadata = await self._metadata(False)
    _, path = file_location(metadata.location)
    return self._text(metadata, path), self._label(path)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    if context == "lexical":
      metadata = await self._metadata(refresh)
      _, path = file_location(metadata.location)
      return self._text(metadata, path)

    solved = await self._get_solved_content(refresh=refresh, materialize_missing=False)
    metadata = solved.metadata
    parts = [f"原件位置：{metadata.location}"]
    if not metadata.available:
      parts.append("原件已失效；保留最后收入的正文。")
    if metadata.issue:
      parts.append(f"当前提取失败：{metadata.issue}。正文对应上次成功修订。")
    if metadata.revision and metadata.revision.scope == "main_document":
      parts.append("DOCX 主文档文字，不含脚注、批注。")
    if solved.text is not None:
      parts.append(solved.text)
    return "\n\n".join(parts)

  @staticmethod
  def _text(metadata: FileMetadata, path: str) -> str:
    parts = [path]
    if not metadata.available:
      parts.append("原件已失效")
    if metadata.issue:
      parts.append(f"提取失败：{metadata.issue}")
    return "\n".join(parts)

  async def get_label(self, *, refresh: bool = False) -> str:
    metadata = await self._metadata(refresh)
    _, path = file_location(metadata.location)
    return self._label(path)

  @staticmethod
  def _label(path: str) -> str:
    return format_label("本地文件", PurePosixPath(path).name)


class LocalFileV2Resolver(LocalFileResolver, rso_type=FILE_RESOLVER_V2):
  body_resolvers: ClassVar[tuple[str, ...]] = (
    "core.text.v1",
    "core.html.v1",
    "core.markdown.v1",
  )
