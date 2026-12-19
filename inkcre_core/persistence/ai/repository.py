from collections.abc import Mapping, Sequence

import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.ai import AIDialectModel, AIModelModel, AIProviderModel


class AIRepository(Repository):
  async def get_model(self, model_id: int) -> AIModelModel | None:
    return await self._session.get(AIModelModel, model_id)

  async def get_provider(self, provider_id: int) -> AIProviderModel | None:
    return await self._session.get(AIProviderModel, provider_id)

  async def get_target(
    self, model_id: int
  ) -> tuple[AIModelModel, AIProviderModel | None] | None:
    """Keep a visible model even if its provider is not visible to this peer."""
    statement = (
      sqlmodel.select(AIModelModel, AIProviderModel)
      .outerjoin(AIProviderModel)
      .where(AIModelModel.id == model_id)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return None if row is None else (row[0], row[1])

  async def list_models(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[AIModelModel], int | None]:
    return await self._page(AIModelModel, lambda row: row.id, limit, cursor)

  async def sync_dialects(self, records: Sequence[Mapping[str, object]]) -> None:
    await self._sync_catalog(AIDialectModel, records, "description", "config_schema")
