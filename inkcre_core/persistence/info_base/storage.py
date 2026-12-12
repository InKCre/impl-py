from collections.abc import Mapping, Sequence
from uuid import UUID

import sqlalchemy
import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.persistence.discovery import metadata_page
from inkcre_core.schemas.info_base.storage import (
  StorageBlobModel,
  StorageModel,
  StorageTypesModel,
)


class StorageRepository(Repository):
  async def get(self, storage_id: int) -> StorageModel:
    return (
      await self._session.scalars(
        sqlmodel.select(StorageModel).where(StorageModel.id == storage_id)
      )
    ).one()

  async def discover_types(self, *, limit: int, after: str | None) -> list[dict]:
    return await metadata_page(
      self._session,
      sqlmodel.select(
        StorageTypesModel.id,
        sqlmodel.func.substr(StorageTypesModel.description, 1, 512).label("description"),
        StorageTypesModel.writable,
      ),
      StorageTypesModel.id,
      limit=limit,
      after=after,
    )

  async def discover_instances(self, *, limit: int, after: int | None) -> list[dict]:
    return await metadata_page(
      self._session,
      sqlmodel.select(
        StorageModel.id,
        StorageModel.type,
        sqlmodel.func.substr(StorageModel.nickname, 1, 160).label("nickname"),
      ),
      StorageModel.id,
      limit=limit,
      after=after,
    )

  async def sync_types(self, values: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(
      StorageTypesModel, values, "description", "config_schema", "writable"
    )

  async def sync_builtins(self, values: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(StorageModel, values, "type", "nickname", "config")

  async def create(self, storage: StorageModel) -> StorageModel:
    self._session.add(storage)
    await self._session.flush()
    return storage

  async def read_blob(self, blob_id: UUID, *, lock: bool = False) -> bytes | None:
    statement = sqlmodel.select(StorageBlobModel.data).where(StorageBlobModel.id == blob_id)
    return await self._one_or_none(statement, lock=lock)

  async def create_blob(self, content: bytes) -> UUID:
    blob = StorageBlobModel(data=content)
    self._session.add(blob)
    await self._session.flush()
    return blob.id

  async def update_blob(self, blob_id: UUID, content: bytes) -> bool:
    result = await self._session.scalars(
      sqlalchemy.update(StorageBlobModel)
      .where(
        sqlmodel.col(StorageBlobModel.id) == blob_id,
      )
      .values(data=content)
      .returning(sqlmodel.col(StorageBlobModel.id))
    )
    return result.one_or_none() is not None

  async def delete_blob(self, blob_id: UUID) -> bool:
    result = await self._session.scalars(
      sqlalchemy.delete(StorageBlobModel)
      .where(
        sqlmodel.col(StorageBlobModel.id) == blob_id,
      )
      .returning(sqlmodel.col(StorageBlobModel.id))
    )
    return result.one_or_none() is not None
