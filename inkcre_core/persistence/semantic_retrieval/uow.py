from inkcre_core.persistence.uow import unit_of_work
from .repository import SemanticRetrievalRepository

semantic_retrieval_uow = unit_of_work(SemanticRetrievalRepository)
