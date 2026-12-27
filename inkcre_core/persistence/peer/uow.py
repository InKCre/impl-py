from inkcre_core.persistence.uow import statement_unit_of_work, unit_of_work
from .repository import PeerRepository

peer_uow = unit_of_work(PeerRepository)
peer_statement = statement_unit_of_work(PeerRepository)
