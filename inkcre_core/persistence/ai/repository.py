from sqlalchemy import select
from sqlmodel import col

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.ai import AIModelModel, AIProviderModel


class AIRepository(Repository):
  async def execution_records(
    self, model_id: int
  ) -> tuple[AIModelModel | None, AIProviderModel | None]:
    statement = (
      select(AIModelModel, AIProviderModel)
      .outerjoin(AIProviderModel, col(AIModelModel.provider) == col(AIProviderModel.id))
      .where(col(AIModelModel.id) == model_id)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], row[1]) if row is not None else (None, None)

  async def get_model(self, model_id: int) -> AIModelModel | None:
    return await self._session.get(AIModelModel, model_id)

  async def get_provider(self, provider_id: int) -> AIProviderModel | None:
    return await self._session.get(AIProviderModel, provider_id)

  async def list_models(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[AIModelModel], int | None]:
    return await self._page(AIModelModel, lambda row: row.id, limit, cursor)
