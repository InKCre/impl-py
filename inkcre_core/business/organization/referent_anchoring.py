from __future__ import annotations

from inkcre_core.business.deployment_config import DeploymentConfigManager
from inkcre_core.business.info_base.resolver import Resolver
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockForm, BlockID
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.organization_behavior import (
  BehaviorAgentConfig,
  ExistingReferentAnchorProposal,
  ExistingReferentAnchorResult,
)

from ._shared import (
  Exploration,
  fetchsert_relation,
  relation_result,
  require_distinct,
  require_endpoints,
)

HAS_MENTION_RELATION = "has mention"
REFERS_TO_RELATION = "refers to"
REFERENT_ANCHORING_BEHAVIOR = "core.organization.behavior.existing-referent-anchoring.v1"
REFERENT_ANCHORING_CONFIG_KEY = "core.organization.existing_referent_anchoring"
REFERENT_ANCHORING_CONFIG_SCHEMA = "core.organization.existing_referent_anchoring.config.v1"

DeploymentConfigManager.register_schema(
  REFERENT_ANCHORING_CONFIG_SCHEMA,
  BehaviorAgentConfig,
  keys=(REFERENT_ANCHORING_CONFIG_KEY,),
)


class ExistingReferentAnchoringBehaviorResolver(
  Exploration,
  Resolver[str, str],
  rso_type=REFERENT_ANCHORING_BEHAVIOR,
):
  config_key = REFERENT_ANCHORING_CONFIG_KEY
  label = "organization behavior: existing referent anchoring"
  request = "Anchor only resolved source mentions to existing identity-bearing Blocks."
  organization_description = (
    "Anchor one source-grounded referring fragment to existing "
    "identity-bearing information."
  )
  judgment_contract = (
    "The source expression meaningfully denotes a reusable referent.",
    "Selected text identifies this mention without unrelated material.",
    "The referent Block already exists and was not created as a temporary label.",
    "The target contains enough identity to distinguish plausible alternatives.",
    "Denotation remains continuous across name, time, environment, and scope.",
    "Plausible competing referents have been considered and excluded.",
    "The anchor improves cross-source or cross-time use rather than graph density.",
  )

  @classmethod
  async def anchor_existing_referent(
    cls,
    source_block_id: BlockID,
    selected_text: str,
    referent_block_id: BlockID,
  ) -> ExistingReferentAnchorResult:
    proposal = ExistingReferentAnchorProposal(
      source_block_id=source_block_id,
      selected_text=selected_text,
      referent_block_id=referent_block_id,
    )
    source_id, target_id = proposal.source_block_id, proposal.referent_block_id
    require_distinct(source_id, target_id)
    async with graph_uow() as uow:
      matches = await uow.blocks.content_match_flags(
        (source_id, target_id), "core.text.v1", proposal.selected_text
      )
      require_endpoints(source_id, target_id, matches)
      source_is_fragment = matches[source_id]
      existing = await cls._existing_path(proposal, source_is_fragment, uow)
      if existing is not None:
        mention, reference = existing
        fragment_id = reference.from_block_id
        link = relation_result(reference, False)
      elif source_is_fragment:
        mention = None
        fragment_id = source_id
        link = await fetchsert_relation(source_id, target_id, REFERS_TO_RELATION, uow)
      else:
        fragment = await uow.blocks.create(
          BlockForm(resolver="core.text.v1", content=proposal.selected_text)
        )
        assert fragment.id is not None
        fragment_id = fragment.id
        mention = await uow.relations.create(source_id, fragment_id, HAS_MENTION_RELATION)
        reference = await uow.relations.create(fragment_id, target_id, REFERS_TO_RELATION)
        link = relation_result(reference, True)

      created = link.created and mention is not None
      return ExistingReferentAnchorResult(
        fragment_block_id=fragment_id,
        fragment_created=created,
        has_mention=relation_result(mention, created) if mention is not None else None,
        refers_to=link,
      )

  @staticmethod
  async def _existing_path(
    proposal: ExistingReferentAnchorProposal,
    source_is_fragment: bool,
    uow: GraphUnitOfWork,
  ) -> tuple[RelationModel | None, RelationModel] | None:
    source, target = proposal.source_block_id, proposal.referent_block_id

    async def reference(block_id: BlockID) -> RelationModel | None:
      links = await uow.relations.get(
        block_id, include_in=False, content=REFERS_TO_RELATION
      )
      return next((link for link in links if link.to_block_id == target), None)

    if source_is_fragment and (direct := await reference(source)):
      return None, direct

    # Keep both original traversal orders when multiple paths match the same text.
    mentions = await uow.relations.get(
      source, include_in=False, content=HAS_MENTION_RELATION
    )
    candidates = await uow.relations.matching_source_ids(
      {link.to_block_id for link in mentions},
      target,
      REFERS_TO_RELATION,
      resolver="core.text.v1",
      content=proposal.selected_text,
    )
    for mention in mentions:
      if mention.to_block_id in candidates and (
        link := await reference(mention.to_block_id)
      ):
        return mention, link
    return None
