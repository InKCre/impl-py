from collections.abc import Mapping, Sequence

import sqlmodel

from inkcre_core.persistence.info_base.graph import (
  FROM_BLOCK,
  TO_BLOCK,
  RELATION_CONTENT,
  RELATION_ID,
)
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.source import SourceModel, SourceTypesModel
from inkcre_core.persistence.discovery import metadata_page


class SourceRepository(Repository):
  # A repository lives for one transaction. Locking another source just
  # means we will need to check the first one again.
  _last_locked: SourceModel | None = None

  def can_reuse_lock(self, source: SourceModel) -> bool:
    return (
      source is self._last_locked
      and source in self._session
      and source not in self._session.deleted
    )

  async def sync_types(self, rows: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(
      SourceTypesModel,
      rows,
      "description",
      "config_schema",
      "collect_config_schema",
      "backfill_config_schema",
    )

  async def get(self, source_id: int, *, lock: bool = False) -> SourceModel | None:
    statement = sqlmodel.select(SourceModel).where(SourceModel.id == source_id)
    # A prior unlocked read may predate another transaction's rename or checkpoint.
    source = await self._one_or_none(
      statement.execution_options(populate_existing=lock), lock=lock
    )
    if lock:
      self._last_locked = source
    return source

  async def get_by_block(self, block_id: int) -> SourceModel | None:
    return (
      await self._session.scalars(
        sqlmodel.select(SourceModel).where(SourceModel.block == block_id)
      )
    ).one_or_none()

  async def linked_sources(self, target: int, *, content: str) -> tuple[SourceModel, ...]:
    """Preserve multiple claims, including repeated links from the same Source."""
    statement = (
      sqlmodel.select(SourceModel)
      .join(RelationModel, FROM_BLOCK == sqlmodel.col(SourceModel.block))
      .where(TO_BLOCK == target, RELATION_CONTENT == content)
      .order_by(RELATION_ID)
    )
    return tuple(await self._session.scalars(statement))

  async def save(self, source: SourceModel) -> None:
    await self._save_and_refresh(source)

  async def get_type(self, type_: str) -> SourceTypesModel | None:
    return await self._session.get(SourceTypesModel, type_)

  async def list_sources(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[SourceModel], int | None]:
    return await self._page(SourceModel, lambda row: row.id, limit, cursor)

  async def list_types(
    self, *, limit: int | None, cursor: str | None
  ) -> tuple[list[SourceTypesModel], str | None]:
    return await self._page(SourceTypesModel, lambda row: row.id, limit, cursor)

  async def discover_types(self, *, limit: int, after: str | None) -> list[dict]:
    return await metadata_page(
      self._session,
      sqlmodel.select(
        SourceTypesModel.id,
        sqlmodel.func.substr(SourceTypesModel.description, 1, 512).label("description"),
      ),
      SourceTypesModel.id,
      limit=limit,
      after=after,
    )

  async def delete(self, source: SourceModel) -> None:
    await self._session.delete(source)
