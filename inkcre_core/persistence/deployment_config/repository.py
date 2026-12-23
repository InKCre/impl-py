from typing import Any

import sqlmodel
from sqlalchemy.dialects.postgresql import insert

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.deployment_config import (
  INTERNAL_CONFIG_PREFIX,
  DeploymentConfigModel,
)


class DeploymentConfigRepository(Repository):
  async def get(
    self, key: str, *, for_update: bool = False, internal: bool = False
  ) -> DeploymentConfigModel | None:
    if key.startswith(INTERNAL_CONFIG_PREFIX) != internal:
      return None
    statement = sqlmodel.select(DeploymentConfigModel).where(
      DeploymentConfigModel.key == key
    )
    return await self._one_or_none(statement, lock=for_update)

  async def list(
    self, *, limit: int | None, cursor: str | None
  ) -> tuple[list[DeploymentConfigModel], str | None]:
    return await self._page(
      DeploymentConfigModel,
      lambda row: row.key,
      limit,
      cursor,
      where=(~sqlmodel.col(DeploymentConfigModel.key).startswith(INTERNAL_CONFIG_PREFIX),),
    )

  async def replace(
    self, key: str, schema_id: str, value: dict[str, Any], *, internal: bool = False
  ) -> tuple[DeploymentConfigModel, bool]:
    if key.startswith(INTERNAL_CONFIG_PREFIX) != internal:
      raise ValueError("Configuration key is reserved for internal use")
    statement = insert(DeploymentConfigModel).values(
      key=key, schema_id=schema_id, value=value
    )
    statement = statement.on_conflict_do_nothing(
      index_elements=[DeploymentConfigModel.key]
    ).returning(DeploymentConfigModel)
    record = (await self._session.scalars(statement)).one_or_none()
    if record is not None:
      return record, True
    statement = (
      sqlmodel.update(DeploymentConfigModel)
      .where(sqlmodel.col(DeploymentConfigModel.key) == key)
      .values(schema_id=schema_id, value=value)
      .returning(DeploymentConfigModel)
    )
    record = (await self._session.scalars(statement)).one()
    return record, False

  async def save(self, record: DeploymentConfigModel) -> None:
    await self._save_and_refresh(record)

  async def delete(self, record: DeploymentConfigModel) -> None:
    await self._session.delete(record)
