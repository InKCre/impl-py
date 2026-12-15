from inkcre_core.persistence.uow import unit_of_work
from .repository import SinkRepository

sink_uow = unit_of_work(SinkRepository)
