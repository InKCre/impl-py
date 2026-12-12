from inkcre_core.business.job import JobHandler
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.organization import RuminationRequest
from inkcre_core.schemas.organization_behavior import AutomaticOrganizationJobParameters

from ._shared import Exploration
from .duplicate_assertion import DuplicateAssertionBehaviorResolver
from .evidence_stance import EvidenceStanceBehaviorResolver
from .referent_anchoring import ExistingReferentAnchoringBehaviorResolver
from .refinement import RefinementBehaviorResolver
from .rumination import RuminationBehaviorResolver
from .supersession import SupersessionBehaviorResolver
from .synthesis import SynthesisBehaviorResolver

RUMINATION_JOB_TYPE = "core.organization.rumination.automatic.v1"
EXPLICIT_RUMINATION_JOB_TYPE = "core.organization.rumination.explicit.v1"
SUPERSESSION_JOB_TYPE = "core.organization.supersession.automatic.v1"
REFINEMENT_JOB_TYPE = "core.organization.refinement.automatic.v1"
EVIDENCE_STANCE_JOB_TYPE = "core.organization.evidence-stance.automatic.v1"
SYNTHESIS_JOB_TYPE = "core.organization.synthesis.automatic.v1"
REFERENT_ANCHORING_JOB_TYPE = "core.organization.existing-referent-anchoring.automatic.v1"
DUPLICATE_ASSERTION_JOB_TYPE = "core.organization.duplicate-assertion.automatic.v1"


class ExplicitRuminationJobHandler(
  JobHandler[RuminationRequest],
  job_type=EXPLICIT_RUMINATION_JOB_TYPE,
  description="Reconsider one explicitly selected Block through rumination.",
  parameters_model=RuminationRequest,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: RuminationRequest) -> bool:
    del parameters
    return await RuminationBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(cls, job: JobModel, parameters: RuminationRequest) -> None:
    del job
    await RuminationBehaviorResolver.ruminate_local(parameters.block)


class _Automatic:
  behavior: type[Exploration | RuminationBehaviorResolver]

  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    return await cls.behavior.can_run_automatic()

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: AutomaticOrganizationJobParameters
  ) -> None:
    await cls.behavior.run_automatic(parameters.max_seeds)


class RuminationJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=RUMINATION_JOB_TYPE,
  description="Automatically reconsider bounded information seeds through rumination.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = RuminationBehaviorResolver


class SupersessionJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=SUPERSESSION_JOB_TYPE,
  description="Automatically judge bounded scoped-supersession candidates.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = SupersessionBehaviorResolver


class RefinementJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=REFINEMENT_JOB_TYPE,
  description="Automatically judge bounded non-dominating refinement candidates.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = RefinementBehaviorResolver


class EvidenceStanceJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=EVIDENCE_STANCE_JOB_TYPE,
  description="Automatically judge bounded attributable evidence stances.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = EvidenceStanceBehaviorResolver


class SynthesisJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=SYNTHESIS_JOB_TYPE,
  description="Automatically create bounded provenance-preserving syntheses.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = SynthesisBehaviorResolver


class ExistingReferentAnchoringJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=REFERENT_ANCHORING_JOB_TYPE,
  description="Automatically anchor bounded mentions to existing referents.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = ExistingReferentAnchoringBehaviorResolver


class DuplicateAssertionJobHandler(
  _Automatic,
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=DUPLICATE_ASSERTION_JOB_TYPE,
  description="Automatically judge bounded provenance-aware duplicate assertions.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  behavior = DuplicateAssertionBehaviorResolver
