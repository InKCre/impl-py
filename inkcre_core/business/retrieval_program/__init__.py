"""Execute the shared v1 retrieval program against the local Core."""

from collections.abc import Sequence

from pydantic import ValidationError

from inkcre_core.business.info_base.services import get_entity_records
from inkcre_core.business.feature_retrieval import FeatureResult, retrieve_features
from inkcre_core.business.graph_retrieval import (
  SemanticPropagation,
  expand,
  propagate,
  seed_blocks,
)
from inkcre_core.business.retrieval import completed, fuse, split_ref
from inkcre_core.schemas.retrieval import (
  RetrievalItem,
  RetrievalResult,
  SeedReason,
  StepStatus,
)

from .contracts import (
  ExpandStep,
  FeatureStep,
  FilterStep,
  FuseStep,
  PropagateStep,
  RetrievalProgram,
  RetrievalProgramResult,
  SeedStep,
  Step,
  StepSummary,
)


class InvalidRetrievalProgram(ValueError):
  code = "invalid_arguments"


async def _seed(step: SeedStep) -> RetrievalResult:
  refs = {ref: split_ref(ref) for ref in step.entities}
  blocks, relations = await get_entity_records(
    {key for kind, key in refs.values() if kind == "block"},
    {key for kind, key in refs.values() if kind == "relation"},
  )
  existing = (
    ref
    for ref, (kind, key) in refs.items()
    if key in (blocks if kind == "block" else relations)
  )
  return completed(
    [
      RetrievalItem(entity=ref, score=1 / rank, reasons=[SeedReason(rank=rank)])
      for rank, ref in enumerate(existing, 1)
    ]
  )


async def _filter(step: FilterStep, prior: dict[str, RetrievalResult]) -> RetrievalResult:
  excluded = {*step.exclude}
  for source in step.exclude_from:
    excluded.update(item.entity for item in prior[source].items)
  items = [
    item
    for item in prior[step.source].items
    if item.entity not in excluded
    and (step.entity_type is None or split_ref(item.entity)[0] == step.entity_type)
  ]
  if step.resolver is None and step.storage is None:
    return completed(items, step.limit)
  block_refs = [item for item in items if split_ref(item.entity)[0] == "block"]
  blocks, _ = await get_entity_records(
    {split_ref(item.entity)[1] for item in block_refs}, ()
  )
  matching = {
    identity
    for identity, block in blocks.items()
    if (step.resolver is None or step.resolver == block.resolver)
    and (step.storage is None or step.storage == block.storage)
  }
  return completed(
    [item for item in block_refs if split_ref(item.entity)[1] in matching], step.limit
  )


async def _run_step(
  step: Step, prior: dict[str, RetrievalResult]
) -> tuple[RetrievalResult, SemanticPropagation | None]:
  match step:
    case SeedStep():
      return await _seed(step), None
    case FeatureStep():
      return await retrieve_features(step), None
    case PropagateStep() | ExpandStep():
      seeds = await seed_blocks(prior[step.source].items, step.seeds_limit)
      if isinstance(step, PropagateStep):
        strategy = None
        if step.query is not None and (step.similarity or step.decision == "model"):
          strategy = await SemanticPropagation.create(
            step.query,
            similarity=step.similarity,
            profile=step.profile,
            use_model=step.decision == "model",
          )
        return await propagate(step, seeds, strategy=strategy), strategy
      return await expand(step, seeds), None
    case FuseStep():
      weights = step.weights if step.weights is not None else (1,) * len(step.inputs)
      return completed(
        fuse([prior[source].items for source in step.inputs], step.k, weights), step.limit
      ), None
    case FilterStep():
      return await _filter(step, prior), None


def _status(steps: Sequence[StepSummary], items: list[RetrievalItem]) -> StepStatus:
  if any(step.status == "limit_reached" for step in steps):
    return "limit_reached"
  if items:
    return "found"
  if any(step.status == "failed" for step in steps):
    return "failed"
  return "not_found"


async def run_retrieval_program(program: object) -> RetrievalProgramResult:
  """Validate the complete program before calling any read or model."""
  try:
    request = RetrievalProgram.model_validate(program)
  except ValidationError as error:
    raise InvalidRetrievalProgram(str(error)) from error
  prior: dict[str, RetrievalResult] = {}
  summaries: list[StepSummary] = []
  for step in request.steps:
    result, strategy = await _run_step(step, prior)
    prior[step.id] = result
    summaries.append(
      StepSummary(
        id=step.id,
        op=step.op,
        count=len(result.items),
        status=result.status,
        errors=result.errors if isinstance(result, FeatureResult) else None,
        decision=(strategy.decision if strategy else "rules")
        if isinstance(step, PropagateStep)
        else None,
        deterministic=(strategy.deterministic if strategy else True)
        if isinstance(step, PropagateStep)
        else None,
        similarity_missing=strategy.similarity_missing if strategy else None,
      )
    )
  items = prior[request.output].items
  return RetrievalProgramResult(
    status=_status(summaries, items),
    deterministic=all(step.deterministic is not False for step in summaries),
    items=items,
    steps=summaries,
  )
