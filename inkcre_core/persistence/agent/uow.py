from inkcre_core.persistence.uow import unit_of_work, statement_unit_of_work
from .repository import AgentRepository

agent_uow = unit_of_work(AgentRepository)
agent_read_uow = statement_unit_of_work(AgentRepository)
