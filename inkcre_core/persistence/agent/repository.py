import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.agent import AgentDefinitionModel, AgentForm


class AgentRepository(Repository):
  async def get(
    self, agent_id: int, *, for_update: bool = False
  ) -> AgentDefinitionModel | None:
    statement = sqlmodel.select(AgentDefinitionModel).where(
      AgentDefinitionModel.id == agent_id
    )
    return await self._one_or_none(statement, lock=for_update)

  async def list(
    self, *, limit: int | None, cursor: int | None
  ) -> tuple[list[AgentDefinitionModel], int | None]:
    return await self._page(AgentDefinitionModel, lambda row: row.id, limit, cursor)

  async def create(self, form: AgentForm) -> AgentDefinitionModel:
    record = AgentDefinitionModel(**form.model_dump())
    self._session.add(record)
    await self._session.flush()
    return record

  async def save(self, record: AgentDefinitionModel) -> None:
    await self._save_and_refresh(record)

  async def delete(self, record: AgentDefinitionModel) -> None:
    await self._session.delete(record)
