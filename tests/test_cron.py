import pytest

from inkcre_core.business.cron import (
  CronManager,
  CronNotFoundError,
  InvalidCronScheduleError,
)
from inkcre_core.business.source.main import SourceNotFoundError
from inkcre_core.database_contract.jobs import SOURCE_COLLECT
from inkcre_core.schemas.cron import CronModel, CronUpdateForm
from tests.database import TestSession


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
