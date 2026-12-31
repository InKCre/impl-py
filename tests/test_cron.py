from datetime import UTC, datetime
from unittest.mock import AsyncMock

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
)
from inkcre_core.business.job import UnknownJobTypeError
from inkcre_core.persistence.cron.repository import CronRepository
from inkcre_core.business.lexical_retrieval import (
  LEXICAL_MAINTAIN_JOB_TYPE,
  LEXICAL_REBUILD_JOB_TYPE,
)
from inkcre_core.business.source.main import SourceNotFoundError
from inkcre_core.database_contract.jobs import SOURCE_COLLECT
from inkcre_core.schemas.cron import CronForm, CronModel, CronUpdateForm
from tests.database import isolated_config


pytestmark = pytest.mark.database


async def test_cron_distinguishes_missing_config_from_an_incompatible_model(
  monkeypatch, empty_graph
):
  midnight = datetime(2026, 5, 1, tzinfo=UTC)
  monkeypatch.setattr(CronRepository, "database_now", AsyncMock(return_value=midnight))
  cron = await CronManager.create(
    CronForm(schedule="0 8 * * *", job_type=LEXICAL_REBUILD_JOB_TYPE)
  )
  assert cron.id is not None
  with isolated_config(CRON_CONFIG_KEY):
    assert await CronManager.check() == 0
    await DeploymentConfigService.replace(
      CRON_CONFIG_KEY, IMAGE_RESOLVER_CONFIG_SCHEMA, {"text_model": 5}
    )
    with pytest.raises(TypeError, match=r"core\.cron"):
      await CronManager.check()
    await DeploymentConfigService.replace(
      CRON_CONFIG_KEY, CRON_CONFIG_SCHEMA_ID, {"timezone": "Asia/Hong_Kong"}
    )
    assert await CronManager.check() == 1
    scheduled = await CronManager.get(cron.id)
    assert scheduled and scheduled.last_scheduled_for == midnight


async def test_disable_cron_after_source_deletion(seed_record):
  # Deleting a Source retains its Cron and the original command.
  parameters = {"source": -1, "config": {}}
  cron = seed_record(
    CronModel(schedule="* * * * *", job_type=SOURCE_COLLECT.id, job_parameters=parameters)
  )
  cron_id = cron.id
  assert cron_id is not None
  stop = CronUpdateForm(enabled=False)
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


async def test_patch_validates_effective_job_before_writing():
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
  with pytest.raises(CronNotFoundError):
    await CronManager.patch(cron.id, CronUpdateForm(enabled=False))
