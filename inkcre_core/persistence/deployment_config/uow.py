from inkcre_core.persistence.uow import unit_of_work
from .repository import DeploymentConfigRepository

configuration_transaction = unit_of_work(DeploymentConfigRepository)
