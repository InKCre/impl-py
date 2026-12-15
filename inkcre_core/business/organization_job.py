from inkcre_core.database_contract import jobs as contracts
from inkcre_core.business.job import JobHandler
from inkcre_core.business.organization_media import (
  MEDIA_INTERPRETATION_JOB_TYPE as MEDIA_INTERPRETATION_JOB_TYPE,
  can_handle_media_interpretation,
  interpret_missing_media,
)
from inkcre_core.schemas.job import JobModel
from inkcre_core.schemas.organization import MediaInterpretationJobParameters


class MediaInterpretationJobHandler(
  JobHandler[MediaInterpretationJobParameters], job_type=contracts.MEDIA_INTERPRETATION
):
  @classmethod
  async def can_handle(cls, parameters: MediaInterpretationJobParameters) -> bool:
    del parameters
    return await can_handle_media_interpretation()

  @classmethod
  async def handle(
    cls, job: JobModel, parameters: MediaInterpretationJobParameters
  ) -> None:
    del parameters
    report = await interpret_missing_media()
    job.state = report.model_dump(mode="json")
