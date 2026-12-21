"""Edit a declared mailing list without changing subscriptions or IMAP state."""

from itertools import batched

import pydantic

from app.business.extension import EXTENSION_HOST
from inkcre_core.business.job import JobHandler
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.job import JobModel

from .newsletter import (
  MAILING_LIST_RESOLVER,
  NEWSLETTER_HTML_RESOLVER,
  NEWSLETTER_TEXT_RESOLVER,
)
from .reconcile import EMAIL_RESOLVER, HTML_RESOLVER, TEXT_RESOLVER, _json, _persisted_id
from .schema import CanonicalMailingList


class MailingListSettings(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", str_strip_whitespace=True)

  block: int = pydantic.Field(gt=0)
  display_name: str | None = pydantic.Field(
    min_length=1, description="Local name, or null to use the publisher's name."
  )
  as_newsletter: pydantic.StrictBool = pydantic.Field(
    description="Use newsletter reading for this list's archived and future mail."
  )


async def _change_reading_mode(
  graph: GraphUnitOfWork, list_ids: set[int], as_newsletter: bool
) -> int:
  # Keep the original publishes edges so changing back needs no IMAP replay.
  edges = await graph.relations.get_outgoing_many(list_ids, content="publishes")
  emails = await graph.blocks.get_many({edge.to_block_id for edge in edges})
  components = await graph.relations.get_outgoing_many(
    {_persisted_id(email) for email in emails if email.resolver == EMAIL_RESOLVER}
  )
  body_ids = {
    edge.to_block_id
    for edge in components
    if (_json(edge.content) or {}).get("role") == "body"
  }
  replacements = {
    TEXT_RESOLVER: NEWSLETTER_TEXT_RESOLVER,
    HTML_RESOLVER: NEWSLETTER_HTML_RESOLVER,
  }
  if not as_newsletter:
    replacements = {value: key for key, value in replacements.items()}
  count = 0
  for batch in batched(body_ids, 100):
    changed = []
    for body in await graph.blocks.get_many(batch):
      if body.resolver in replacements:
        body.resolver = replacements[body.resolver]
        changed.append(body)
    await graph.blocks.save_many(changed)
    count += len(changed)
  return count


class ManageMailingList(
  JobHandler[MailingListSettings],
  job_type="extensions.mail.manage_mailing_list.v1",
  description="Set the local name and newsletter reading mode of an existing mailing list",
  parameters_model=MailingListSettings,
  default_timeout_seconds=300,
):
  @classmethod
  async def can_handle(cls, parameters: MailingListSettings) -> bool:
    return "inkcre/mail" in EXTENSION_HOST.running

  @classmethod
  async def handle(cls, job: JobModel, parameters: MailingListSettings) -> None:
    async with graph_uow() as graph:
      target = await graph.blocks.get(parameters.block)
      if target is None or target.resolver != MAILING_LIST_RESOLVER:
        raise ValueError("Expected an existing Mail mailing list Block")
      identity = CanonicalMailingList.model_validate_json(target.content).list_id
      lists = await graph.blocks.find_json_field(MAILING_LIST_RESOLVER, "list_id", identity)
      mode_changed = False
      for block in lists:
        root = CanonicalMailingList.model_validate_json(block.content)
        mode_changed |= root.as_newsletter != parameters.as_newsletter
        root.display_name = parameters.display_name
        root.as_newsletter = parameters.as_newsletter
        block.content = root.model_dump_json(exclude_defaults=True)
      await graph.blocks.save_many(lists)
      changed = 0
      if mode_changed:
        changed = await _change_reading_mode(
          graph, {_persisted_id(block) for block in lists}, parameters.as_newsletter
        )
    job.state = {"lists": len(lists), "bodies_changed": changed}
