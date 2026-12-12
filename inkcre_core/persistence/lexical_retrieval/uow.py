from inkcre_core.persistence.uow import unit_of_work
from .repository import LexicalRepository

lexical_uow = unit_of_work(LexicalRepository)
