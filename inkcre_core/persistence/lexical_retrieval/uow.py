from inkcre_core.persistence.uow import statement_unit_of_work, unit_of_work
from .repository import LexicalRepository

lexical_uow = unit_of_work(LexicalRepository)
lexical_read_uow = statement_unit_of_work(LexicalRepository)
