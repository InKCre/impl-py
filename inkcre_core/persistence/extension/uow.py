from inkcre_core.persistence.uow import unit_of_work
from .repository import ExtensionRepository

extension_uow = unit_of_work(ExtensionRepository)
