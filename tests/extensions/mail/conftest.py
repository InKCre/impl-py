"""One intentionally disposable graph for each Mail acceptance scenario."""

import pytest

from extensions.mail import Extension
from extensions.mail.source import Source
from inkcre_core.business.info_base.resolver import register_core_resolvers
from inkcre_core.business.info_base.storage import StorageManager
from inkcre_core.business.job import JobManager
from inkcre_core.business.source import SourceManager
from inkcre_core.schemas.extension import ExtensionModel
from tests.database import TestSession


@pytest.fixture
def exclude_mailbox(request: pytest.FixtureRequest, disposable_database: str):
  if "mail_acceptance" not in disposable_database:
    pytest.skip("run pdm run test:mail for an isolated mail_acceptance database")
  # Check the database name before allowing a destructive fixture to run.
  request.getfixturevalue("empty_graph")

  def exclude(name: str) -> None:
    with TestSession.begin() as db:
      extension = db.get(ExtensionModel, "inkcre/mail") or ExtensionModel(
        name="inkcre/mail"
      )
      extension.config = {
        "default_excluded_mailboxes": {"names": [name], "special_uses": []}
      }
      db.add(extension)

  exclude("Excluded")
  return exclude


@pytest.fixture
async def mail_source_type(exclude_mailbox):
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
