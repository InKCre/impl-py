"""Independent automatic and explicit Organization Jobs."""

from inkcre_core.business.job import JobHandler
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.organization import RuminationRequest, VideoOrganizationRequest
from inkcre_core.schemas.organization_behavior import AutomaticOrganizationJobParameters

from .duplicate_assertion import DuplicateAssertionBehaviorResolver
from .evidence_stance import EvidenceStanceBehaviorResolver
from .referent_anchoring import ExistingReferentAnchoringBehaviorResolver
from .refinement import RefinementBehaviorResolver
from .rumination import RuminationBehaviorResolver
from .supersession import SupersessionBehaviorResolver
from .synthesis import SynthesisBehaviorResolver
from .video_organization import VideoOrganizationBehaviorResolver


RUMINATION_JOB_TYPE = "core.organization.rumination.automatic.v1"
EXPLICIT_RUMINATION_JOB_TYPE = "core.organization.rumination.explicit.v1"
SUPERSESSION_JOB_TYPE = "core.organization.supersession.automatic.v1"
REFINEMENT_JOB_TYPE = "core.organization.refinement.automatic.v1"
EVIDENCE_STANCE_JOB_TYPE = "core.organization.evidence-stance.automatic.v1"
SYNTHESIS_JOB_TYPE = "core.organization.synthesis.automatic.v1"
REFERENT_ANCHORING_JOB_TYPE = "core.organization.existing-referent-anchoring.automatic.v1"
DUPLICATE_ASSERTION_JOB_TYPE = "core.organization.duplicate-assertion.automatic.v1"
EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE = "core.organization.video.explicit.v1"
AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE = "core.organization.video.automatic.v1"


class ExplicitVideoOrganizationJobHandler(
  JobHandler[VideoOrganizationRequest],
  job_type=EXPLICIT_VIDEO_ORGANIZATION_JOB_TYPE,
  description="Organize one explicitly selected video, with optional recomputation.",
  parameters_model=VideoOrganizationRequest,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: VideoOrganizationRequest) -> bool:
    del parameters
    return await VideoOrganizationBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(cls, job: JobModel, parameters: VideoOrganizationRequest) -> None:
    del job
    await VideoOrganizationBehaviorResolver.organize_local(
      parameters.block, recompute=parameters.recompute
    )


class AutomaticVideoOrganizationJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=AUTOMATIC_VIDEO_ORGANIZATION_JOB_TYPE,
  description="Automatically organize bounded video seeds.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await VideoOrganizationBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: AutomaticOrganizationJobParameters
  ) -> None:
    del job
    await VideoOrganizationBehaviorResolver.run_automatic(parameters.max_seeds)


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
    # A claimed Job executes here; it must not delegate another execution.
    await RuminationBehaviorResolver.ruminate_local(parameters.block)


class RuminationJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=RUMINATION_JOB_TYPE,
  description="Automatically reconsider bounded information seeds through rumination.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await RuminationBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await RuminationBehaviorResolver.run_automatic(parameters.max_seeds)


class SupersessionJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=SUPERSESSION_JOB_TYPE,
  description="Automatically judge bounded scoped-supersession candidates.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await SupersessionBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await SupersessionBehaviorResolver.run_automatic(parameters.max_seeds)


class RefinementJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=REFINEMENT_JOB_TYPE,
  description="Automatically judge bounded non-dominating refinement candidates.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await RefinementBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await RefinementBehaviorResolver.run_automatic(parameters.max_seeds)


class EvidenceStanceJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=EVIDENCE_STANCE_JOB_TYPE,
  description="Automatically judge bounded attributable evidence stances.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await EvidenceStanceBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await EvidenceStanceBehaviorResolver.run_automatic(parameters.max_seeds)


class SynthesisJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=SYNTHESIS_JOB_TYPE,
  description="Automatically create bounded provenance-preserving syntheses.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await SynthesisBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await SynthesisBehaviorResolver.run_automatic(parameters.max_seeds)


class ExistingReferentAnchoringJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=REFERENT_ANCHORING_JOB_TYPE,
  description="Automatically anchor bounded mentions to existing referents.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await ExistingReferentAnchoringBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await ExistingReferentAnchoringBehaviorResolver.run_automatic(parameters.max_seeds)


class DuplicateAssertionJobHandler(
  JobHandler[AutomaticOrganizationJobParameters],
  job_type=DUPLICATE_ASSERTION_JOB_TYPE,
  description="Automatically judge bounded provenance-aware duplicate assertions.",
  parameters_model=AutomaticOrganizationJobParameters,
  default_timeout_seconds=1800,
):
  @classmethod
  async def can_handle(cls, parameters: AutomaticOrganizationJobParameters) -> bool:
    del parameters
    return await DuplicateAssertionBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(
    cls,
    job: JobModel,
    parameters: AutomaticOrganizationJobParameters,
  ) -> None:
    del job
    await DuplicateAssertionBehaviorResolver.run_automatic(parameters.max_seeds)
