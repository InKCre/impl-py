"""A fresh mail graph for persistence tests and real IMAP acceptance."""

import pytest

from extensions.mail import Extension
from extensions.mail.source import Source
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SourceManager


@pytest.fixture
async def mail_source_type(empty_graph):
  register_core_resolvers()
  Extension.load_decoders()
  await StorageManager.setup_builtin_storages_async()
  await SourceManager.sync_source_types_async()
  await JobManager.sync_job_types()
  return f"{Source.__module__}.{Source.__qualname__}"


@pytest.fixture
async def source(mail_source_type):
  return await SourceManager.create(
    mail_source_type,
    config={"parameters": {"host": "mail.invalid", "username": "me", "password": "test"}},
  )
