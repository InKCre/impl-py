from functools import partial

from inkcre_core.persistence.uow import statement_unit_of_work, unit_of_work
from inkcre_core.schemas.info_base.block import ResolverType

from .repository import SemanticRetrievalRepository


def semantic_retrieval_uow(excluded_resolvers: tuple[ResolverType, ...] = ()):
  return unit_of_work(
    partial(SemanticRetrievalRepository, excluded_resolvers=excluded_resolvers)
  )()


def semantic_read_uow(excluded_resolvers: tuple[ResolverType, ...] = ()):
  return statement_unit_of_work(
    partial(SemanticRetrievalRepository, excluded_resolvers=excluded_resolvers)
  )()
