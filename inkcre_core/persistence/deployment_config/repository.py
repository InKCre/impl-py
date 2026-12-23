from collections.abc import Mapping
import datetime
from typing import Any

import sqlmodel
from sqlalchemy.dialects.postgresql import insert

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.deployment_config import (
  EXTENSION_PROGRAM_RECEIPT_SCHEMA,
  INTERNAL_CONFIG_PREFIX,
  DeploymentConfigModel,
)

RECEIPT_RETENTION = datetime.timedelta(days=30)
_RECEIPT_PRUNE_LIMIT = 100


class DeploymentConfigRepository(Repository):
  async def get(
    self, key: str, *, for_update: bool = False
  ) -> DeploymentConfigModel | None:
    if key.startswith(INTERNAL_CONFIG_PREFIX):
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
    self, key: str, schema_id: str, value: dict[str, Any]
  ) -> tuple[DeploymentConfigModel, bool]:
    if key.startswith(INTERNAL_CONFIG_PREFIX):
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

  async def get_receipt(self, identity: str) -> Mapping[str, Any] | None:
    """Read one retained action receipt."""
    created_at = sqlmodel.col(DeploymentConfigModel.created_at)
    return await self._session.scalar(
      sqlmodel.select(DeploymentConfigModel.value).where(
        DeploymentConfigModel.key == INTERNAL_CONFIG_PREFIX + identity,
        DeploymentConfigModel.schema_id == EXTENSION_PROGRAM_RECEIPT_SCHEMA,
        created_at > sqlmodel.func.statement_timestamp() - RECEIPT_RETENTION,
      )
    )

  async def save_receipt(self, identity: str, value: dict[str, Any]) -> None:
    """Store one receipt and prune a bounded batch of expired ones in one statement."""
    key = sqlmodel.col(DeploymentConfigModel.key)
    created_at = sqlmodel.col(DeploymentConfigModel.created_at)
    schema = sqlmodel.col(DeploymentConfigModel.schema_id)
    receipt_key = INTERNAL_CONFIG_PREFIX + identity
    now = sqlmodel.func.statement_timestamp()
    stale = (schema == EXTENSION_PROGRAM_RECEIPT_SCHEMA) & (
      created_at <= now - RECEIPT_RETENTION
    )
    # Upsert owns the current key. Pruning skips rows locked by concurrent actions.
    expired = (
      sqlmodel.select(key)
      .where(
        key.startswith(INTERNAL_CONFIG_PREFIX, autoescape=True),
        key != receipt_key,
        stale,
      )
      .limit(_RECEIPT_PRUNE_LIMIT)
      .with_for_update(skip_locked=True)
    )
    saved = (
      insert(DeploymentConfigModel)
      .values(
        key=receipt_key,
        schema_id=EXTENSION_PROGRAM_RECEIPT_SCHEMA,
        value=value,
        created_at=now,
      )
      .on_conflict_do_update(
        index_elements=[key],
        set_={"value": value, "created_at": now},
        where=stale,
      )
      .returning(key)
      .cte("saved")
    )
    pruned = (
      sqlmodel.delete(DeploymentConfigModel)
      .where(key.in_(expired), sqlmodel.select(saved.c.key).exists())
      .cte("pruned")
    )
    query = sqlmodel.select(saved.c.key).add_cte(pruned)
    (await self._session.execute(query)).scalar_one()

  async def save(self, record: DeploymentConfigModel) -> None:
    await self._save_and_refresh(record)

  async def delete(self, record: DeploymentConfigModel) -> None:
    await self._session.delete(record)
