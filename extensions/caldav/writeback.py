"""Publish opted-in calendar PUTs to their original Nextcloud collections."""

from hashlib import sha256
import os
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.business.extension import EXTENSION_HOST
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.job import JobModel, JobStatus

from .config import CalDAVConfig
from .resolver import compose_resource
from .schema import (
  CALENDAR,
  COLLECTION,
  MEMBER,
  Collection,
  CollectionContent,
  GraphContent,
  Resource,
  is_strong_etag,
)

EXTENSION_NAME = "inkcre/caldav"


class WritebackParameters(BaseModel):
  model_config = ConfigDict(extra="forbid")
  collection_id: int = Field(gt=0)
  resource_id: int = Field(gt=0)
  content_sha256: str = Field(pattern="^[0-9a-f]{64}$")
  predecessor_id: int | None = Field(default=None, gt=0)


def credentials() -> tuple[str, str] | None:
  username = os.environ.get("INKCRE_NEXTCLOUD_CALDAV_USERNAME")
  password = os.environ.get("INKCRE_NEXTCLOUD_CALDAV_PASSWORD")
  return (username, password) if username and password else None


class NextcloudWriteback(
  JobHandler[WritebackParameters],
  job_type="inkcre.caldav.nextcloud-writeback.v1",
  description="Send an opted-in calendar edit to its original Nextcloud collection",
  parameters_model=WritebackParameters,
  default_timeout_seconds=60,
):
  @classmethod
  async def can_handle(cls, parameters: WritebackParameters) -> bool:
    if EXTENSION_NAME not in EXTENSION_HOST.running or not credentials():
      return False
    if parameters.predecessor_id is None:
      return True
    predecessor = await JobManager.get(parameters.predecessor_id)
    return predecessor is None or predecessor.status.terminal

  @classmethod
  async def handle(cls, job: JobModel, parameters: WritebackParameters) -> None:
    predecessor_etag = None
    if parameters.predecessor_id is not None:
      previous = await JobManager.get(parameters.predecessor_id)
      if (
        previous is None
        or previous.type != cls.type
        or previous.parameters.get("resource_id") != parameters.resource_id
        or previous.parameters.get("collection_id") != parameters.collection_id
        or previous.status != JobStatus.FINISHED
        or "etag" not in previous.state
      ):
        job.state = {"result": "blocked"}
        raise ValueError("Previous Nextcloud writeback requires reconciliation")
      predecessor_etag = previous.state["etag"]
      if predecessor_etag is not None and (
        not isinstance(predecessor_etag, str) or not is_strong_etag(predecessor_etag)
      ):
        raise ValueError("Previous Nextcloud writeback has no usable ETag")
    async with graph_uow(repeatable_read=True) as uow:
      block = await uow.blocks.get(parameters.resource_id)
      if block is None or block.resolver != CALENDAR or block.storage is not None:
        job.state = {"result": "withdrawn"}
        return
      content = GraphContent.model_validate_json(block.content)
      binding = content.nextcloud
      if (
        binding is None
        or job.id is None
        or binding.job_id is None
        or job.id > binding.job_id
      ):
        raise ValueError("Nextcloud writeback has no matching DAV intent")
      etag = binding.etag if parameters.predecessor_id is None else predecessor_etag
      if job.id != binding.job_id:
        job.state = {"result": "superseded", "etag": etag}
        return
      collection = await uow.blocks.get(parameters.collection_id)
      membership = await uow.relations.get(
        parameters.resource_id, include_out=False, content=MEMBER
      )
      if (
        collection is None
        or collection.resolver != COLLECTION
        or not any(link.from_ == parameters.collection_id for link in membership)
      ):
        job.state = {"result": "withdrawn", "etag": etag}
        return
      publication = CollectionContent.model_validate_json(collection.content)
      if not publication.published or publication.path != binding.collection_path:
        job.state = {"result": "withdrawn", "etag": etag}
        return
      resource = await compose_resource(block, uow)
    body = resource.text.encode()
    if sha256(body).hexdigest() != parameters.content_sha256:
      job.state = {"result": "local_changed", "etag": etag}
      return

    installed = await EXTENSION_HOST.get(EXTENSION_NAME)
    config = CalDAVConfig.model_validate(installed.config).nextcloud_writeback
    auth = credentials()
    if (
      EXTENSION_NAME not in EXTENSION_HOST.running
      or config is None
      or config.collections.get(binding.collection_path) != binding.collection_url
      or auth is None
    ):
      job.state = {"result": "disabled"}
      raise ValueError("Nextcloud writeback binding is disabled or changed")
    url = binding.collection_url + quote(binding.href, safe="!$&'()*+,;=:@")
    headers = {"Content-Type": "text/calendar; charset=utf-8"}
    if etag is None:
      headers["If-None-Match"] = "*"
    else:
      headers["If-Match"] = etag
    try:
      async with httpx.AsyncClient(auth=auth, follow_redirects=False, timeout=15) as client:
        async with client.stream("PUT", url, content=body, headers=headers) as response:
          status = response.status_code
          remote_etag = response.headers.get("etag", "")
        if status in (200, 201, 204) and not is_strong_etag(remote_etag):
          remote_etag = await readback_etag(client, url, body)
    except httpx.HTTPError:
      job.state = {"result": "transport_error"}
      raise RuntimeError("Nextcloud writeback request failed") from None
    if status == 412:
      job.state = {"result": "conflict", "http_status": status}
      raise ValueError("Nextcloud resource changed since the last known ETag")
    if status not in (200, 201, 204):
      job.state = {"result": "http_error", "http_status": status}
      raise RuntimeError(f"Nextcloud rejected writeback with HTTP {status}")
    if not is_strong_etag(remote_etag):
      job.state = {"result": "missing_etag", "http_status": status}
      raise RuntimeError("Nextcloud accepted writeback without a verified strong ETag")
    job.state = {"result": "applied", "etag": remote_etag}


async def readback_etag(client: httpx.AsyncClient, url: str, body: bytes) -> str:
  """Accept a missing PUT validator only for an exact, strongly validated readback."""
  async with client.stream("GET", url) as response:
    etag = response.headers.get("etag", "")
    if response.status_code != 200 or not is_strong_etag(etag):
      return ""
    offset = 0
    async for chunk in response.aiter_bytes():
      end = offset + len(chunk)
      if end > len(body) or chunk != body[offset:end]:
        return ""
      offset = end
    return etag if offset == len(body) else ""


async def enqueue_writeback(
  uow: GraphUnitOfWork, collection: Collection, resource: Resource
) -> None:
  assert collection.block_id is not None and resource.block_id is not None
  assert uow.job_admission is not None
  assert resource.nextcloud is not None
  block = await uow.blocks.get(resource.block_id)
  assert block is not None
  content = await compose_resource(block, uow)
  parameters = WritebackParameters(
    collection_id=collection.block_id,
    resource_id=resource.block_id,
    predecessor_id=resource.nextcloud.job_id,
    content_sha256=sha256(content.text.encode()).hexdigest(),
  )
  job = await JobManager.create_in_uow(
    NextcloudWriteback.type, parameters.model_dump(mode="json"), uow=uow.job_admission
  )
  assert job.id is not None
  resource.nextcloud.job_id = job.id
  envelope = GraphContent.model_validate_json(block.content)
  envelope.nextcloud = resource.nextcloud
  await uow.blocks.edit_block(
    resource.block_id, content=envelope.model_dump_json(exclude_none=True)
  )
