"""Exact, extensible information-organization behaviors."""

from inkcre_core.schemas.organization import VideoOrganizationRequest
from inkcre_core.schemas.organization_behavior import (
  VideoOrganizationConfig,
  VideoOrganizationProposal,
  VideoOrganizationWriteResult,
)

from .bootstrap import register_core_organization_behaviors
from .contracts import (
  OrganizationAgentNotFoundError,
  OrganizationBlockNotFoundError,
  OrganizationBudgetExceededError,
  OrganizationDelegationError,
  OrganizationError,
  OrganizationExecutionError,
  OrganizationNotConfiguredError,
)
from .duplicate_assertion import (
  DUPLICATES_ASSERTION_RELATION,
  DuplicateAssertionBehaviorResolver,
)
from .evidence_stance import (
  CHALLENGES_RELATION,
  SUPPORTS_RELATION,
  EvidenceStanceBehaviorResolver,
)
from .referent_anchoring import (
  HAS_MENTION_RELATION,
  REFERS_TO_RELATION,
  ExistingReferentAnchoringBehaviorResolver,
)
from .refinement import REFINES_RELATION, RefinementBehaviorResolver
from .rumination import (
  RUMINATION_CAPABILITY,
  RUMINATION_CONFIG_KEY,
  RUMINATION_CONFIG_SCHEMA,
  RuminationBehaviorResolver,
)
from .supersession import (
  EDITED_RELATION,
  SUPERSEDES_RELATION,
  SupersessionBehaviorResolver,
)
from .synthesis import SYNTHESIS_RELATION, SynthesisBehaviorResolver
from .video_organization import (
  VIDEO_ORGANIZATION_BEHAVIOR,
  VIDEO_ORGANIZATION_CAPABILITY,
  VIDEO_ORGANIZATION_CONFIG_KEY,
  VIDEO_ORGANIZATION_CONFIG_SCHEMA,
  VideoOrganizationBehaviorResolver,
)
from .jobs import (
  AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE,
  EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE,
  AutomaticVideoOrganizationJobHandler,
  ExplicitVideoOrganizationJobHandler,
)
from .tools import (
  ANCHOR_EXISTING_REFERENT_TOOL,
  CREATE_SYNTHESIS_TOOL,
  DRAFT_GRAPH_TOOL,
  GET_DRAFT_GRAPH_SCHEMA_TOOL,
  RECORD_DUPLICATE_ASSERTION_TOOL,
  RECORD_EVIDENCE_STANCE_TOOL,
  RECORD_ORGANIZATION_CANDIDATE_TOOL,
  RECORD_REFINEMENT_TOOL,
  RECORD_SUPERSESSION_TOOL,
  RECORD_VIDEO_ORGANIZATION_TOOL,
  SUBMIT_GRAPH_TOOL,
)


__all__ = [
  "ANCHOR_EXISTING_REFERENT_TOOL",
  "AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE",
  "AutomaticVideoOrganizationJobHandler",
  "CHALLENGES_RELATION",
  "CREATE_SYNTHESIS_TOOL",
  "DRAFT_GRAPH_TOOL",
  "DUPLICATES_ASSERTION_RELATION",
  "DuplicateAssertionBehaviorResolver",
  "EDITED_RELATION",
  "EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE",
  "EvidenceStanceBehaviorResolver",
  "ExistingReferentAnchoringBehaviorResolver",
  "ExplicitVideoOrganizationJobHandler",
  "GET_DRAFT_GRAPH_SCHEMA_TOOL",
  "HAS_MENTION_RELATION",
  "OrganizationAgentNotFoundError",
  "OrganizationBlockNotFoundError",
  "OrganizationBudgetExceededError",
  "OrganizationDelegationError",
  "OrganizationError",
  "OrganizationExecutionError",
  "OrganizationNotConfiguredError",
  "RECORD_DUPLICATE_ASSERTION_TOOL",
  "RECORD_EVIDENCE_STANCE_TOOL",
  "RECORD_ORGANIZATION_CANDIDATE_TOOL",
  "RECORD_REFINEMENT_TOOL",
  "RECORD_SUPERSESSION_TOOL",
  "RECORD_VIDEO_ORGANIZATION_TOOL",
  "REFERS_TO_RELATION",
  "REFINES_RELATION",
  "RUMINATION_CAPABILITY",
  "RUMINATION_CONFIG_KEY",
  "RUMINATION_CONFIG_SCHEMA",
  "RuminationBehaviorResolver",
  "SUBMIT_GRAPH_TOOL",
  "SUPERSEDES_RELATION",
  "SUPPORTS_RELATION",
  "SYNTHESIS_RELATION",
  "SupersessionBehaviorResolver",
  "SynthesisBehaviorResolver",
  "RefinementBehaviorResolver",
  "VIDEO_ORGANIZATION_BEHAVIOR",
  "VIDEO_ORGANIZATION_CAPABILITY",
  "VIDEO_ORGANIZATION_CONFIG_KEY",
  "VIDEO_ORGANIZATION_CONFIG_SCHEMA",
  "VideoOrganizationBehaviorResolver",
  "VideoOrganizationConfig",
  "VideoOrganizationProposal",
  "VideoOrganizationRequest",
  "VideoOrganizationWriteResult",
  "register_core_organization_behaviors",
]
