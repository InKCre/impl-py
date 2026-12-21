import asyncio

from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.ai import AIExecutionRequirement, AIManager
from inkcre_core.business.info_base.resolver import ResolverManager
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.business.source import SourceManager
from inkcre_core.context import can_execute
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.organization import (
  MediaInterpretationJobParameters,
  MediaInterpretationRequest,
  RuminationRequest,
)
from inkcre_core.schemas.organization_behavior import AutomaticOrganizationJobParameters

from ._shared import Exploration
from .duplicate_assertion import DuplicateAssertionBehaviorResolver
from .evidence_stance import EvidenceStanceBehaviorResolver
from .referent_anchoring import ExistingReferentAnchoringBehaviorResolver
from .reference_policy import collection_rule
from .references import ReferenceExpansionBehaviorResolver, collected_references
from .summary import (
  MaterialSummaryBehaviorResolver,
  MaterialSourceTooLongError,
  MaterialSourceUnavailableError,
)
from .refinement import RefinementBehaviorResolver
from .rumination import RuminationBehaviorResolver
from .supersession import SupersessionBehaviorResolver
from .synthesis import SynthesisBehaviorResolver
from .media_interpretation import MediaInterpretationBehaviorResolver

RUMINATION_JOB_TYPE = contracts.RUMINATION.id
EXPLICIT_RUMINATION_JOB_TYPE = contracts.EXPLICIT_RUMINATION.id
SUPERSESSION_JOB_TYPE = contracts.SUPERSESSION.id
REFINEMENT_JOB_TYPE = contracts.REFINEMENT.id
EVIDENCE_STANCE_JOB_TYPE = contracts.EVIDENCE_STANCE.id
SYNTHESIS_JOB_TYPE = contracts.SYNTHESIS.id
REFERENT_ANCHORING_JOB_TYPE = contracts.REFERENT_ANCHORING.id
DUPLICATE_ASSERTION_JOB_TYPE = contracts.DUPLICATE_ASSERTION.id
EXPLICIT_MEDIA_INTERPRETATION_JOB_TYPE = contracts.EXPLICIT_MEDIA_INTERPRETATION.id
MEDIA_INTERPRETATION_JOB_TYPE = contracts.MEDIA_INTERPRETATION.id


class ExplicitRuminationJobHandler(
  JobHandler[RuminationRequest], job_type=contracts.EXPLICIT_RUMINATION
):
  @classmethod
  async def can_handle(cls, parameters: RuminationRequest) -> bool:
    del parameters
    return await RuminationBehaviorResolver.can_run_automatic()

  @classmethod
  async def handle(cls, job: JobModel, parameters: RuminationRequest) -> None:
    del job
    await RuminationBehaviorResolver.ruminate_local(parameters.block)


class ExplicitMediaInterpretationJobHandler(
  JobHandler[MediaInterpretationRequest], job_type=contracts.EXPLICIT_MEDIA_INTERPRETATION
):
  @classmethod
  async def can_handle(cls, parameters: MediaInterpretationRequest) -> bool:
    return await MediaInterpretationBehaviorResolver.can_handle_block(parameters.block)

  @classmethod
  async def handle(cls, job: JobModel, parameters: MediaInterpretationRequest) -> None:
    del job
    await MediaInterpretationBehaviorResolver.interpret_local(
      parameters.block, recompute=parameters.recompute
    )


_AutomaticJob = JobHandler[AutomaticOrganizationJobParameters]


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


class RuminationJobHandler(_Automatic, _AutomaticJob, job_type=contracts.RUMINATION):
  behavior = RuminationBehaviorResolver


class SupersessionJobHandler(_Automatic, _AutomaticJob, job_type=contracts.SUPERSESSION):
  behavior = SupersessionBehaviorResolver


class RefinementJobHandler(_Automatic, _AutomaticJob, job_type=contracts.REFINEMENT):
  behavior = RefinementBehaviorResolver


class EvidenceStanceJobHandler(
  _Automatic, _AutomaticJob, job_type=contracts.EVIDENCE_STANCE
):
  behavior = EvidenceStanceBehaviorResolver


class SynthesisJobHandler(_Automatic, _AutomaticJob, job_type=contracts.SYNTHESIS):
  behavior = SynthesisBehaviorResolver


class ExistingReferentAnchoringJobHandler(
  _Automatic, _AutomaticJob, job_type=contracts.REFERENT_ANCHORING
):
  behavior = ExistingReferentAnchoringBehaviorResolver


class DuplicateAssertionJobHandler(
  _Automatic, _AutomaticJob, job_type=contracts.DUPLICATE_ASSERTION
):
  behavior = DuplicateAssertionBehaviorResolver


class ReferenceExpansionJobHandler(
  JobHandler[contracts.ReferenceExpansionParameters], job_type=contracts.REFERENCE_EXPANSION
):
  @classmethod
  async def can_handle(cls, parameters: contracts.ReferenceExpansionParameters) -> bool:
    async with graph_uow() as uow:
      root = await uow.blocks.get(parameters.block)
    if root is None:
      return True  # Report an invalid selection instead of waiting for another Peer.
    owner = ResolverManager.RESOLVER_CLS.get(root.resolver)
    if owner is None or not can_execute(owner):
      return False
    if parameters.action == "collect" and parameters.source is not None:
      source = await SourceManager.get(parameters.source)
      if source is not None:
        target = SourceManager.source_class(source.type)
        return target is not None and can_execute(target)
    return True

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: contracts.ReferenceExpansionParameters
  ) -> None:
    rule = None
    if parameters.automatic_collection is not None:
      rule = await collection_rule(parameters.automatic_collection)
      if rule is None:
        job.state = {"items": []}
        return
    items = await ReferenceExpansionBehaviorResolver.expand_references(
      parameters.block,
      collect=parameters.action == "collect",
      urls=parameters.urls,
      source_id=parameters.source,
      rule=rule,
    )
    job.state = {"items": items}
    if rule is not None and rule.summary_model is not None:
      urls = [item["url"] for item in items if item["status"] == "collected"]
      if urls:
        summary = await JobManager.create(
          contracts.MATERIAL_SUMMARY.id,
          {"references_of": parameters.block, "model": rule.summary_model, "urls": urls},
        )
        job.state["summary_job"] = summary.id


class MaterialSummaryJobHandler(
  JobHandler[contracts.MaterialSummaryParameters], job_type=contracts.MATERIAL_SUMMARY
):
  @classmethod
  async def can_handle(cls, parameters: contracts.MaterialSummaryParameters) -> bool:
    return await AIManager.can_execute(
      parameters.root.model,
      AIExecutionRequirement(
        capability="chat",
        input_modalities=frozenset({"text"}),
        output_modalities=frozenset({"text"}),
      ),
    )

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: contracts.MaterialSummaryParameters
  ) -> None:
    selection = parameters.root
    if isinstance(selection, contracts.SummarizeBlock):
      targets = [selection.block]
    else:
      references = await collected_references(selection.references_of)
      if selection.urls is not None:
        if set(selection.urls).difference(references):
          raise ValueError("Summarize only collected references of this Block")
        targets = list(dict.fromkeys(references[url] for url in selection.urls))
      else:
        targets = list(dict.fromkeys(references.values()))

    slots = asyncio.Semaphore(3)

    async def process(original: int) -> dict:
      async with slots:
        try:
          summary = await MaterialSummaryBehaviorResolver.summarize_material(
            original, model=selection.model
          )
        except MaterialSourceUnavailableError:
          reason = "no_readable_content"
        except MaterialSourceTooLongError:
          reason = "source_too_long"
        except Exception as exc:
          reason = type(exc).__name__
        else:
          return {"original": original, "status": "summarized", "summary": summary}
        return {"original": original, "status": "summary_failed", "reason": reason}

    job.state = {
      "items": list(await asyncio.gather(*(process(target) for target in targets)))
    }


class MediaInterpretationJobHandler(
  JobHandler[MediaInterpretationJobParameters], job_type=contracts.MEDIA_INTERPRETATION
):
  @classmethod
  async def can_handle(cls, parameters: MediaInterpretationJobParameters) -> bool:
    del parameters
    return await MediaInterpretationBehaviorResolver.can_handle_automatic()

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: MediaInterpretationJobParameters
  ) -> None:
    report = await MediaInterpretationBehaviorResolver.interpret_missing_media(
      after_block=parameters.after_block,
      retry_deferred=parameters.retry_deferred,
    )
    job.state = report.model_dump(mode="json")
