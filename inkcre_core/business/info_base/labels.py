"""Resolve labels from a result page without opening objects in Storage."""

from collections.abc import Iterable
import datetime

from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.persistence.lexical_retrieval.uow import lexical_read_uow
from inkcre_core.schemas.info_base.block import BlockModel

from inkcre_core.libs.obsrv.main import DiagnosticLogger

logger = DiagnosticLogger(__name__)


async def read_labels(
  blocks: Iterable[BlockModel], *, required: bool = False, refresh: bool = False
) -> dict[int, str]:
  """Use inline labels, file names and matching projections, in one batch.

  Optional display labels may degrade to entity references. Consumers using
  labels as model input must distinguish missing labels from resolver failures.
  """
  labels: dict[int, str] = {}
  versions: dict[int, datetime.datetime] = {}
  for block in blocks:
    identity = block.id
    if identity is None or identity in labels or identity in versions:
      continue
    if block.storage is not None:
      if filename := block.filename:
        labels[identity] = filename
      elif block.updated_at is not None:
        versions[identity] = block.updated_at
      continue
    try:
      labels[identity] = await ResolverManager.get(block).get_label(refresh=refresh)
    except Exception:
      if required:
        raise
      logger.debug("Label unavailable for Block %s", identity, exc_info=True)
  if versions:
    try:
      async with lexical_read_uow() as repository:
        labels.update(await repository.current_labels(versions))
    except Exception:
      if required:
        raise
      logger.warning(
        "Projected labels unavailable for %d Blocks", len(versions), exc_info=True
      )
  return labels
