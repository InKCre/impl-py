"""Edit a declared mailing list without changing subscriptions or IMAP state."""

import pydantic

from app.business.extension import EXTENSION_HOST
from inkcre_core.business.job import JobHandler
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base import BlockModel, RelationModel
from inkcre_core.schemas.job import JobModel

from .newsletter import BODY_RESOLVERS, MAILING_LIST_RESOLVER
from .reconcile import _json, locked_lists, published_emails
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
  graph: GraphUnitOfWork, lists: tuple[BlockModel, ...], as_newsletter: bool
) -> int:
  # Keep the original publishes edges so changing back needs no IMAP replay.
  email_ids = (await published_emails(graph, lists)).keys()
  body_ids: set[int] = set()

  def collect(edge: RelationModel) -> None:
    if (_json(edge.content) or {}).get("role") == "body":
      body_ids.add(edge.to_block_id)

  await graph.relations.scan_for_endpoints(email_ids, endpoint="from", visit=collect)
  changed = 0
  for plain, newsletter in BODY_RESOLVERS.values():
    old, new = (plain, newsletter) if as_newsletter else (newsletter, plain)
    changed += await graph.blocks.replace_resolver(body_ids, old, new)
  return changed


class ManageMailingList(
  JobHandler[MailingListSettings],
  job_type="extensions.mail.manage_mailing_list.v1",
  description="Set the local name and newsletter reading mode of an existing mailing list",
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
      lists = await locked_lists(graph, identity)
      if not any(row.id == parameters.block for row in lists):
        raise ValueError("Mailing list changed before applying settings")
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
        changed = await _change_reading_mode(graph, lists, parameters.as_newsletter)
    job.state = {"lists": len(lists), "bodies_changed": changed}
