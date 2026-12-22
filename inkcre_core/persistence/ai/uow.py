from inkcre_core.persistence.uow import statement_unit_of_work, unit_of_work
from .repository import AIRepository

ai_uow = unit_of_work(AIRepository)
ai_read_uow = statement_unit_of_work(AIRepository)
