from inkcre_core.persistence.uow import unit_of_work
from .repository import AIRepository

ai_uow = unit_of_work(AIRepository)
