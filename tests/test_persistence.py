import asyncio
from uuid import uuid4

import pytest

from inkcre_core.persistence.cron.uow import cron_uow
from inkcre_core.persistence.deployment_config.uow import configuration_transaction
from inkcre_core.schemas.cron import CronModel

pytestmark = pytest.mark.database


async def test_keyset_pages_and_rollback():
  prefix = f"tests.page.{uuid4().hex}"

  with pytest.raises(RuntimeError, match="abort"):
    async with configuration_transaction() as configs:
      for suffix in ("b", "a"):
        await configs.replace(prefix + suffix, "tests.v1", {})
      rows, end = await configs.list(limit=None, cursor=prefix)
      assert [r.key for r in rows[:2]] == [prefix + "a", prefix + "b"]
      assert end is None
      first, cursor = await configs.list(limit=1, cursor=prefix)
      assert first == rows[:1] and cursor == rows[0].key
      assert await configs.list(limit=len(rows) - 1, cursor=cursor) == (rows[1:], None)
      assert await configs.list(limit=1, cursor=rows[-1].key) == ([], None)
      raise RuntimeError("abort")
  async with configuration_transaction() as configs:
    assert await configs.get(prefix + "a") is None


async def test_skip_locked_only_skips_during_a_competing_claim():

  async with cron_uow() as writer:
    types, _ = await writer.jobs.list_types(limit=1, cursor=None)
    cron = CronModel(schedule="0 * * * *", job_type=types[0].id, enabled=False)
    await writer.crons.save(cron)
    assert cron.id is not None
    cron_id = cron.id
  try:
    async with cron_uow() as other, asyncio.timeout(5):
      async with cron_uow() as owner:
        scheduled = await owner.crons.get(cron_id, lock=True)
        assert scheduled is not None
        scheduled.schedule = "15 * * * *"
        await owner.crons.save(scheduled)
        previous = await other.crons.get(cron_id)
        assert previous is not None and previous.schedule == cron.schedule
        assert await other.crons.get(cron_id, lock=True, skip_locked=True) is None
      claimed = await other.crons.get(cron_id, lock=True, skip_locked=True)
      assert claimed is not None and claimed.schedule == scheduled.schedule
  finally:
    async with cron_uow() as cleanup:
      await cleanup.crons.delete(cron)
