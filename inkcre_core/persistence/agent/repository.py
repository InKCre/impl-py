import sqlmodel

from inkcre_core.persistence.repository import Repository
from inkcre_core.schemas.agent import AgentDefinitionModel, AgentForm
from inkcre_core.schemas.ai import AIModelCapability, AIModelModel


class AgentRepository(Repository):
  async def get(
    self, agent_id: int, *, for_update: bool = False
  ) -> AgentDefinitionModel | None:
    statement = sqlmodel.select(AgentDefinitionModel).where(
      AgentDefinitionModel.id == agent_id
    )
    return await self._one_or_none(statement, lock=for_update)

  async def thread_inputs(
    self, agent_id: int
  ) -> tuple[AgentDefinitionModel, tuple[AIModelCapability, ...]] | None:
    """Read the prompt, tools and model capabilities from one statement snapshot."""
    statement = (
      sqlmodel.select(AgentDefinitionModel, sqlmodel.col(AIModelModel.capabilities))
      .join(AIModelModel)
      .where(AgentDefinitionModel.id == agent_id)
    )
    row = (await self._session.execute(statement)).one_or_none()
    return (row[0], row[1]) if row else None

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
