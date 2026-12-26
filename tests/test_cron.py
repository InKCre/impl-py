import pytest

from inkcre_core.business.cron import (
  CRON_CONFIG_KEY,
  CRON_CONFIG_SCHEMA_ID,
  CronManager,
  CronNotFoundError,
  InvalidCronScheduleError,
)
from inkcre_core.business.deployment_config import DeploymentConfigService
from inkcre_core.business.info_base.resolver.image import (
  IMAGE_RESOLVER_CONFIG_SCHEMA,
  ImageResolverConfig,
)
from inkcre_core.business.job import UnknownJobTypeError
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_MAINTAIN_JOB_TYPE,
  LEXICAL_REBUILD_JOB_TYPE,
)
from inkcre_core.business.source.main import SourceNotFoundError
from inkcre_core.database_contract.jobs import SOURCE_COLLECT
from inkcre_core.schemas.cron import CronForm, CronModel, CronUpdateForm
from tests.database import TestSession


@pytest.mark.database
def test_cron_distinguishes_missing_config_from_an_incompatible_model(async_runner):
  async def scenario():
    previous = await DeploymentConfigService.read(CRON_CONFIG_KEY)
    try:
      await DeploymentConfigService.delete(CRON_CONFIG_KEY)
      assert (await CronManager._timezone()).key == "UTC"
      await DeploymentConfigService.replace(
        CRON_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, {"text_model": 5}
      )
      assert await DeploymentConfigService.get(CRON_CONFIG_KEY) == ImageResolverConfig(
        text_model=5
      )
      with pytest.raises(
        TypeError, match=r"core\.cron.*CronDeploymentConfig.*ImageResolverConfig"
      ):
        await CronManager.check()
      await DeploymentConfigService.replace(
        CRON_CONFIG_KEY, CRON_CONFIG_SCHEMA_ID, {"timezone": "Asia/Hong_Kong"}
      )
      assert (await CronManager._timezone()).key == "Asia/Hong_Kong"
    finally:
      if previous is None:
        await DeploymentConfigService.delete(CRON_CONFIG_KEY)
      else:
        await DeploymentConfigService.replace(
          CRON_CONFIG_KEY, previous.schema_id, previous.value
        )

  async_runner.run(scenario())


@pytest.mark.database
def test_disable_cron_after_source_deletion(async_runner):
  # Deleting a Source retains its Cron and the original command.
  parameters = {"source": -1, "config": {}}
  with TestSession() as db:
    cron = CronModel(
      schedule="* * * * *", job_type=SOURCE_COLLECT.id, job_parameters=parameters
    )
    db.add(cron)
    db.commit()
    cron_id = cron.id
    assert cron_id is not None

  async def scenario():
    stop = CronUpdateForm(enabled=False)
    try:
      for _ in range(2):
        stopped = await CronManager.patch(cron_id, stop)
        assert not stopped.enabled and stopped.job_parameters == parameters
      edited = await CronManager.patch(
        cron_id, CronUpdateForm(enabled=False, schedule="0 * * * *", job_timeout_seconds=90)
      )
      assert edited.job_parameters == parameters
      assert edited.schedule == "0 * * * *" and edited.job_timeout_seconds == 90
      with pytest.raises(SourceNotFoundError):
        await CronManager.patch(cron_id, CronUpdateForm(enabled=True))
      with pytest.raises(SourceNotFoundError):
        await CronManager.patch(
          cron_id, CronUpdateForm(enabled=False, job_parameters=parameters)
        )
      with pytest.raises(InvalidCronScheduleError):
        await CronManager.patch(cron_id, CronUpdateForm(enabled=False, schedule="bad"))
      saved = await CronManager.get(cron_id)
      assert saved is not None and not saved.enabled
    finally:
      await CronManager.delete(cron_id)
    with pytest.raises(CronNotFoundError):
      await CronManager.patch(cron_id, stop)

  async_runner.run(scenario())


@pytest.mark.database
def test_patch_validates_effective_job_before_writing(async_runner):
  async def scenario():
    cron = await CronManager.create(
      CronForm(
        schedule="* * * * *",
        job_type=LEXICAL_REBUILD_JOB_TYPE,
        job_parameters={"options": {"max_records": 10}},
        job_timeout_seconds=60,
      )
    )
    assert cron.id is not None
    try:
      with pytest.raises(UnknownJobTypeError):
        await CronManager.patch(cron.id, CronUpdateForm(job_type="unknown"))
      changed = await CronManager.patch(
        cron.id, CronUpdateForm(job_type=LEXICAL_MAINTAIN_JOB_TYPE)
      )
      assert changed.job_parameters == cron.job_parameters
      assert changed.job_timeout_seconds == 60
      cleared = await CronManager.patch(
        cron.id, CronUpdateForm(job_timeout_seconds=None, job_parameters={})
      )
      assert cleared.job_type == LEXICAL_MAINTAIN_JOB_TYPE
      assert cleared.job_timeout_seconds is None
      assert cleared.job_parameters["options"]["max_records"] == 100
    finally:
      await CronManager.delete(cron.id)

  async_runner.run(scenario())
