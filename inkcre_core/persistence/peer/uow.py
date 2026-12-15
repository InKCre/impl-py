from inkcre_core.persistence.uow import unit_of_work
from .repository import PeerRepository

peer_uow = unit_of_work(PeerRepository)
