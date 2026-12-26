from __future__ import annotations

from dataclasses import dataclass
from itertools import chain
import json
import typing
from contextlib import asynccontextmanager, contextmanager

from inkcre_core.business.agent import AgentManager, AgentNotFoundError, TurnTermination
from inkcre_core.business.deployment_config import DeploymentConfig
from inkcre_core.business.info_base.commands import reconcile_block
from inkcre_core.business.info_base.resolver import (
  Resolver,
  ResolverManager,
  UnknownResolverError,
  UnsupportedResolverCapability,
)
from inkcre_core.libs.obsrv.main import DiagnosticLogger
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.ai import TextContentPart, UserMessage
from inkcre_core.schemas.info_base.block import BlockForm, BlockID, BlockModel, ResolverType
from inkcre_core.schemas.info_base.relation import RelationID, RelationModel
from inkcre_core.schemas.organization import RuminationConfig
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  CandidateWriteResult,
  RelationWriteResult,
)

from .contracts import (
  OrganizationAgentNotFoundError,
  OrganizationBlockNotFoundError,
  OrganizationBudgetExceededError,
  OrganizationNotConfiguredError,
)

CANDIDATE_RELATION = "candidate for"
DEFERRED_RELATION_PREFIX = "media_interpretation:deferred:v1:"
_CONTEXT_RELATION_LIMIT = 20


class _Behavior(typing.Protocol):
  __rsotype__: ResolverType
  organization_description: str

  @classmethod
  async def record_candidate(cls, block_id: BlockID) -> CandidateWriteResult: ...


def is_behavior(cls: type[Resolver] | None) -> typing.TypeGuard[type[_Behavior]]:
  return (
    cls is not None
    and isinstance(getattr(cls, "organization_description", None), str)
    and callable(getattr(cls, "record_candidate", None))
  )


def behavior_resolvers() -> dict[ResolverType, type[_Behavior]]:
  return {
    key: cls
    for key, cls in sorted(ResolverManager.RESOLVER_CLS.items())
    if is_behavior(cls)
  }


async def find_descriptor(
  behavior: ResolverType, uow: GraphUnitOfWork
) -> BlockModel | None:
  resolver = ResolverManager.get(BlockModel(resolver=behavior, content=""))
  return await resolver.get_existing_async(uow.blocks)


async def get_or_create_descriptor(
  behavior: ResolverType,
  uow: GraphUnitOfWork,
) -> BlockModel:
  if descriptor := await find_descriptor(behavior, uow):
    return descriptor
  # First writers of different candidates still need the same descriptor.
  await uow.blocks.acquire_transaction_lock(f"organization.descriptor:{behavior}")
  return await reconcile_block(BlockForm(resolver=behavior, content=""), uow.blocks)


class BehaviorResolver(Resolver[str, str], rso_type=None):
  """A built-in behavior describes itself and accepts candidate Blocks."""

  organization_description: str
  label: str

  async def get_text(
    self,
    *,
    context: typing.Literal["default", "lexical"] = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    return self.organization_description

  async def get_label(self, *, refresh: bool = False) -> str:
    return self.label

  @classmethod
  async def record_candidate(cls, block_id: BlockID) -> CandidateWriteResult:
    async with graph_uow() as uow:
      return await cls._write_candidate(block_id, uow)

  @classmethod
  async def _write_candidate(
    cls, block_id: BlockID, uow: GraphUnitOfWork
  ) -> CandidateWriteResult:
    if await uow.blocks.lock_resolver(block_id) is None:
      raise OrganizationBlockNotFoundError(f"Block {block_id} does not exist")
    descriptor = await get_or_create_descriptor(cls.__rsotype__, uow)
    descriptor_id = _block_id(descriptor)
    if block_id == descriptor_id:
      raise ValueError("An Organization behavior cannot be its own candidate")
    link = await fetchsert_relation(block_id, descriptor_id, CANDIDATE_RELATION, uow)
    return CandidateWriteResult(
      descriptor_block_id=descriptor_id,
      relation_id=link.relation_id,
      created=link.created,
    )


async def candidate_seed_ids(
  behavior: ResolverType,
  limit: int,
) -> tuple[BlockID, ...]:
  if limit <= 0:
    return ()
  async with graph_uow() as uow:
    descriptor = await find_descriptor(behavior, uow)
    if descriptor is None:
      return ()
    return await uow.relations.random_incoming_sources(
      _block_id(descriptor), CANDIDATE_RELATION, limit
    )


async def _block_ids(limit: int, *, random: bool) -> tuple[BlockID, ...]:
  if limit <= 0:
    return ()
  async with graph_uow() as uow:
    return await uow.blocks.select_ids(
      limit,
      exclude_resolvers=tuple(behavior_resolvers()),
      random_order=random,
    )


async def recent_relation_endpoint_ids(
  limit: int,
  *,
  contents: typing.Collection[str] = (),
) -> tuple[BlockID, ...]:
  if limit <= 0:
    return ()
  async with graph_uow() as uow:
    relations = await uow.relations.recent(limit, contents=contents)
  return tuple(
    dict.fromkeys(
      endpoint
      for relation in relations
      for endpoint in (relation.from_block_id, relation.to_block_id)
    )
  )


def merge_seed_categories(
  max_seeds: int,
  *categories: typing.Collection[BlockID],
) -> tuple[BlockID, ...]:
  """Reserve one position per non-empty category, then fill in priority order."""
  first = (next(iter(group)) for group in categories if group)
  return tuple(dict.fromkeys(chain(first, *categories)))[:max_seeds]


async def select_seeds(
  behavior: ResolverType,
  limit: int,
  logger: DiagnosticLogger,
  signals: typing.Callable[[int], typing.Awaitable[tuple[BlockID, ...] | None]]
  | None = None,
) -> tuple[BlockID, ...]:
  candidates = await candidate_seed_ids(behavior, limit)
  priority = await signals(limit) if signals else None
  recent = await _block_ids(limit, random=False)
  middle = (
    merge_seed_categories(limit, priority, recent) if priority is not None else recent
  )
  random = await _block_ids(limit, random=True)
  seeds = merge_seed_categories(limit, candidates, middle, random)
  logger.info(
    "organization.seeds.selected",
    extra={
      "behavior": behavior,
      "max_seeds": limit,
      "candidate_count": len(candidates),
      "strong_count" if priority is not None else "recent_count": len(middle),
      "random_count": len(random),
      "seed_block_ids": seeds,
    },
  )
  return seeds


def exploration_config(key: str, schema_id: str) -> DeploymentConfig[BehaviorAgentConfig]:
  return DeploymentConfig(key, schema_id, BehaviorAgentConfig)


type AgentConfig = (
  DeploymentConfig[BehaviorAgentConfig] | DeploymentConfig[RuminationConfig]
)


async def configured_agent_available(setting: AgentConfig) -> bool:
  config = await setting.get()
  return config is not None and await AgentManager.can_execute(config.agent, "text")


@contextmanager
def continue_after_seed_failure(
  logger: DiagnosticLogger,
  behavior: ResolverType,
  seed_block_id: BlockID,
) -> typing.Generator[None, None, None]:
  """Recover only candidate-local failures in an automatic attempt."""
  try:
    yield
  except (OrganizationBlockNotFoundError, OrganizationBudgetExceededError) as error:
    logger.warning(
      "organization.seed.considered",
      extra={
        "behavior": behavior,
        "seed_block_ids": (seed_block_id,),
        "outcome": "recoverable_failure",
        "reason": (
          "seed_missing"
          if isinstance(error, OrganizationBlockNotFoundError)
          else "model_call_limit"
        ),
      },
    )


async def run_configured_agent(setting: AgentConfig, message: UserMessage) -> None:
  config = await setting.get()
  if config is None:
    raise OrganizationNotConfiguredError(
      f"Organization behavior {setting.key!r} is not configured"
    )
  try:
    thread = await AgentManager.create_thread(config.agent)
  except AgentNotFoundError as error:
    raise OrganizationAgentNotFoundError(
      f"Configured Organization Agent {config.agent} does not exist"
    ) from error
  outcome = await thread.start_turn(message)
  if outcome == TurnTermination.MAX_MODEL_CALLS:
    raise OrganizationBudgetExceededError(
      "Organization Agent exceeded its per-Turn model-call budget"
    )


def context_part(context: typing.Mapping[str, object]) -> TextContentPart:
  return TextContentPart(
    text=json.dumps(context, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
  )


type ContextView = typing.Literal["seed", "rumination", "media"]


@dataclass(frozen=True)
class Neighborhood:
  block: BlockModel
  view: ContextView
  relations: tuple[RelationModel, ...]
  neighbors: dict[int, BlockModel]

  @classmethod
  async def load(cls, focal: BlockID | BlockModel, view: ContextView) -> Neighborhood:
    """Load the selected edges now, then resolve labels outside the transaction."""
    async with graph_uow() as uow:
      if isinstance(focal, int):
        key = focal
        neighbors: dict[BlockID, BlockModel] = {}
      else:
        key = _block_id(focal)
        neighbors = {key: focal}
      if view == "seed":
        latest = await uow.relations.get_endpoint_page(
          (key,), endpoint="both", limit=_CONTEXT_RELATION_LIMIT
        )
        relations = latest[::-1]
      elif view == "media":
        outgoing = await uow.relations.get_endpoint_page(
          (key,), endpoint="from", limit=_CONTEXT_RELATION_LIMIT
        )
        incoming = await uow.relations.get_endpoint_page(
          (key,), endpoint="to", limit=_CONTEXT_RELATION_LIMIT
        )
        relations = tuple(
          edge
          for edge in outgoing
          + tuple(edge for edge in incoming if edge.from_block_id != key)
          if not edge.content.startswith(DEFERRED_RELATION_PREFIX)
        )
      else:
        relations = tuple(sorted(await uow.relations.get(key), key=_relation_id))
      ids = {key}
      ids.update(
        edge.to_block_id if edge.from_block_id == key else edge.from_block_id
        for edge in relations
      )
      for block in await uow.blocks.get_many(ids - neighbors.keys()):
        neighbors[_block_id(block)] = block
      if key not in neighbors:
        raise OrganizationBlockNotFoundError(f"Block {key} does not exist")
      return cls(neighbors[key], view, relations, neighbors)

  async def describe(self, focal_label: str | None = None) -> list[dict[str, object]]:
    context: list[dict[str, object]] = []
    labels: dict[int, str | None] = {}
    if focal_label is not None:
      labels[_block_id(self.block)] = focal_label
    for edge in self.relations:
      outgoing = edge.from_block_id == self.block.id
      key = edge.to_block_id if outgoing else edge.from_block_id
      other = self.neighbors.get(key)
      if other is not None and key not in labels:
        try:
          labels[key] = await ResolverManager.get(other).get_label()
        except (UnknownResolverError, UnsupportedResolverCapability):
          labels[key] = None
        except Exception:
          if self.view == "seed":
            raise
          DiagnosticLogger().debug(
            "Could not project neighbor label", exc_info=True, extra={"block": key}
          )
      direction = "outgoing" if outgoing else "incoming"
      if self.view == "rumination" and key == self.block.id:
        direction = "self"
      neighbor: dict[str, object] = {"id": key, "label": labels.get(key)}
      row: dict[str, object] = {
        "direction": direction,
        "content" if self.view == "seed" else "property": edge.content,
        "other_block": neighbor,
      }
      if self.view != "media":
        row["id"] = edge.id
        neighbor["resolver"] = other.resolver if other is not None else None
      context.append(row)
    return context


async def build_seed_message(
  request: str,
  judgment_contract: tuple[str, ...],
  seed_id: BlockID,
) -> UserMessage | None:
  """Resolve one bounded seed neighborhood without holding a DB transaction."""
  neighborhood = await Neighborhood.load(seed_id, "seed")
  block = neighborhood.block
  try:
    resolver = ResolverManager.get(block)
    text = await resolver.get_text(materialize_missing=False)
    label = await resolver.get_label()
  except (UnknownResolverError, UnsupportedResolverCapability):
    return None
  if text is None or not text.strip():
    return None

  context = {
    "request": request,
    "judgment_contract": judgment_contract,
    "seed_block": {
      "id": seed_id,
      "resolver": block.resolver,
      "label": label,
      "text": text,
    },
    "direct_relations": await neighborhood.describe(label),
    "exploration": (
      "The seed and its direct relations are only a starting point. Use the declared "
      "retrieval, Resolver, and graph tools when more evidence is needed. Persist only "
      "through the exact behavior tool, or cautiously mark a different behavior candidate."
    ),
  }
  return UserMessage(content=(context_part(context),))


async def fetchsert_relation(
  from_block_id: BlockID,
  to_block_id: BlockID,
  content: str,
  uow: GraphUnitOfWork,
) -> RelationWriteResult:
  proposed = RelationModel(
    from_block_id=from_block_id, to_block_id=to_block_id, content=content
  )
  relation = await uow.relations.fetchsert(proposed)
  return relation_result(relation, relation is proposed)


def relation_result(relation: RelationModel, created: bool) -> RelationWriteResult:
  return RelationWriteResult(relation_id=_relation_id(relation), created=created)


def require_distinct(left: BlockID, right: BlockID) -> None:
  if left == right:
    raise ValueError("Organization relation endpoints must be different")


def require_endpoints(
  left: BlockID, right: BlockID, found: typing.Container[BlockID]
) -> None:
  missing = tuple(block_id for block_id in (left, right) if block_id not in found)
  if missing:
    raise OrganizationBlockNotFoundError(f"Blocks do not exist: {missing!r}")


@asynccontextmanager
async def relation_write(
  left: BlockID, right: BlockID
) -> typing.AsyncGenerator[GraphUnitOfWork, None]:
  require_distinct(left, right)
  async with graph_uow() as uow:
    require_endpoints(left, right, await uow.blocks.existing_ids((left, right)))
    yield uow


async def record_predecessor(
  source: BlockID,
  predecessor: BlockID,
  content: typing.Literal["refines", "supersedes"],
  conflict: str,
) -> RelationWriteResult:
  async with relation_write(source, predecessor) as uow:
    if await uow.relations.has_directed_path(predecessor, source, content):
      raise ValueError(conflict)
    return await fetchsert_relation(source, predecessor, content, uow)


def _block_id(block: BlockModel) -> BlockID:
  if block.id is None:  # pragma: no cover - persisted Block invariant
    raise RuntimeError("Persisted Block has no ID")
  return block.id


def _relation_id(relation: RelationModel) -> RelationID:
  if relation.id is None:  # pragma: no cover - persisted Relation invariant
    raise RuntimeError("Persisted Relation has no ID")
  return relation.id


class Exploration(BehaviorResolver, rso_type=None):
  """Shared execution for the six built-in bounded-context judgments."""

  agent_config: DeploymentConfig[BehaviorAgentConfig]
  request: str
  judgment_contract: tuple[str, ...]

  # These six published reads have shorter descriptions than Resolver's defaults.
  async def get_text(
    self,
    *,
    context: typing.Literal["default", "lexical"] = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str:
    """get text"""
    return self.organization_description

  async def get_label(self, *, refresh: bool = False) -> str:
    """get label"""
    return self.label

  @staticmethod
  async def _signals(limit: int) -> tuple[BlockID, ...] | None:
    return None

  @classmethod
  async def can_run_automatic(cls) -> bool:
    return await configured_agent_available(cls.agent_config)

  @classmethod
  async def run_automatic(cls, max_seeds: int) -> None:
    logger = DiagnosticLogger(f"inkcre.{cls.__module__}")
    for seed in await select_seeds(cls.__rsotype__, max_seeds, logger, cls._signals):
      with continue_after_seed_failure(logger, cls.__rsotype__, seed):
        message = await build_seed_message(cls.request, cls.judgment_contract, seed)
        if message is None:
          outcome, reason = "unresolved", "text_unavailable"
        else:
          await run_configured_agent(cls.agent_config, message)
          outcome, reason = "considered", "agent_completed"
        logger.info(
          "organization.seed.considered",
          extra={
            "behavior": cls.__rsotype__,
            "seed_block_ids": (seed,),
            "outcome": outcome,
            "reason": reason,
          },
        )
