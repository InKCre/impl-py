from inkcre_core.persistence.uow import statement_unit_of_work, unit_of_work
from .repository import ExtensionRepository

extension_uow = unit_of_work(ExtensionRepository)
extension_read = statement_unit_of_work(ExtensionRepository)
