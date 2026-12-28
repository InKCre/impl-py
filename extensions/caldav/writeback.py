import asyncio
from dataclasses import dataclass
from hashlib import sha256
import os
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.business.extension import EXTENSION_HOST
from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.persistence.info_base.uow import GraphUnitOfWork, graph_uow
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.job import JobModel, JobStatus

from .config import CalDAVConfig
from .graph import DAVGraph, dav_transaction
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
_UNKNOWN_PUT_RESULTS = frozenset({"transport_error", "missing_etag"})
_TRANSIENT_HTTP_FAILURES = frozenset({500, 502, 503, 504})
_TRANSIENT_TRANSPORT_ERRORS = (
  httpx.TimeoutException,
  httpx.NetworkError,
  httpx.ProxyError,
  httpx.RemoteProtocolError,
)
_PUT_SUCCESS = frozenset({200, 201, 204})
_RETRY_DELAY_SECONDS = 1


class _TransientNextcloudError(RuntimeError):
  pass


def _transport_failure(error: httpx.HTTPError, message: str) -> RuntimeError:
  if isinstance(error, _TRANSIENT_TRANSPORT_ERRORS):
    return _TransientNextcloudError(message)
  return RuntimeError(message)


def _unknown_put(job: JobModel) -> bool:
  # A gateway can lose the upstream response after the origin committed a PUT.
  result = job.state.get("result")
  return result in _UNKNOWN_PUT_RESULTS or (
    result == "http_error" and job.state.get("http_status") in _TRANSIENT_HTTP_FAILURES
  )


class WritebackParameters(BaseModel):
  model_config = ConfigDict(extra="forbid")
  collection_id: int = Field(gt=0)
  resource_id: int = Field(gt=0)
  content_sha256: str = Field(pattern="^[0-9a-f]{64}$")
  predecessor_id: int | None = Field(default=None, gt=0)


@dataclass(frozen=True)
class PreviousVersion:
  etag: str | None
  uncertain: set[str]
  conflict: bool = False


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
      if job.id != binding.job_id:
        job.state = {"result": "superseded"}
        return
      collection = await uow.blocks.get(parameters.collection_id)
      membership = await uow.relations.get(
        parameters.resource_id, include_out=False, content=MEMBER
      )
      if (
        collection is None
        or collection.resolver != COLLECTION
        or not any(link.from_block_id == parameters.collection_id for link in membership)
      ):
        job.state = {"result": "withdrawn"}
        return
      publication = CollectionContent.model_validate_json(collection.content)
      if not publication.published or publication.path != binding.collection_path:
        job.state = {"result": "withdrawn"}
        return
      resource = await compose_resource(block, uow)
    body = resource.text.encode()
    if sha256(body).hexdigest() != parameters.content_sha256:
      job.state = {"result": "local_changed"}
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
    previous = await cls.predecessor_version(job, parameters, binding.etag)
    url = binding.collection_url + quote(binding.href, safe="!$&'()*+,;=:@")
    async with httpx.AsyncClient(auth=auth, follow_redirects=False, timeout=15) as client:
      await write_version(client, url, job, previous, body)

  @classmethod
  async def predecessor_version(
    cls, job: JobModel, parameters: WritebackParameters, initial_etag: str | None
  ) -> PreviousVersion:
    """Find the last confirmed validator and any later PUTs with unknown outcomes."""
    assert job.id is not None
    successor, predecessor = job.id, parameters.predecessor_id
    uncertain: set[str] = set()
    while predecessor is not None and predecessor < successor:
      previous = await JobManager.get(predecessor)
      if previous is None or previous.type != cls.type or not previous.status.terminal:
        break
      intent = cls.validate_parameters(previous.parameters)
      if (
        intent.resource_id != parameters.resource_id
        or intent.collection_id != parameters.collection_id
      ):
        break
      result = previous.state.get("result")
      if previous.status == JobStatus.FINISHED and "etag" in previous.state:
        return PreviousVersion(confirmed_etag(previous.state["etag"]), uncertain)
      if result == "conflict":
        return PreviousVersion(None, set(), conflict=True)
      if _unknown_put(previous):
        uncertain.add(intent.content_sha256)
        if "base_etag" in previous.state:
          return PreviousVersion(confirmed_etag(previous.state["base_etag"]), uncertain)
      elif result not in {
        "superseded",
        "withdrawn",
        "local_changed",
        "blocked",
        "recovery_unverified",
      }:
        break
      successor, predecessor = predecessor, intent.predecessor_id
    if predecessor is None:
      return PreviousVersion(initial_etag, uncertain)
    job.state = {"result": "blocked", "predecessor_id": predecessor}
    raise ValueError(
      f"Inspect previous Nextcloud writeback Job {predecessor} before retrying"
    )


def confirmed_etag(value: object) -> str | None:
  if value is None or (isinstance(value, str) and is_strong_etag(value)):
    return value
  raise ValueError("Previous Nextcloud writeback has no usable ETag")


async def write_version(
  client: httpx.AsyncClient,
  url: str,
  job: JobModel,
  previous: PreviousVersion,
  body: bytes,
) -> None:
  current_digest = sha256(body).hexdigest()
  etag = previous.etag
  pending_put = None
  for retry in (False, True):
    try:
      if previous.uncertain or previous.conflict:
        try:
          etag, already_current = await reconcile_version(
            client, url, job, previous, current_digest
          )
        finally:
          # Keep the uncertain PUT visible to a successor if readback is interrupted.
          if pending_put is not None and job.state.get("result") == "recovery_unverified":
            job.state = pending_put
        if already_current:
          job.state = {"result": "applied", "etag": etag}
          return
      await put_version(client, url, job, etag, body)
      return
    except _TransientNextcloudError:
      if retry:
        raise
      if _unknown_put(job):
        pending_put = job.state
        previous = PreviousVersion(etag, {current_digest})
      await asyncio.sleep(_RETRY_DELAY_SECONDS)


async def reconcile_version(
  client: httpx.AsyncClient,
  url: str,
  job: JobModel,
  previous: PreviousVersion,
  current_digest: str,
) -> tuple[str | None, bool]:
  job.state = {"result": "recovery_unverified", "reason": "interrupted"}
  observed = None
  try:
    async with client.stream("GET", url) as response:
      status = response.status_code
      etag = response.headers.get("etag", "")
      if status == 200 and is_strong_etag(etag):
        digest = sha256()
        async for chunk in response.aiter_bytes():
          digest.update(chunk)
        observed = digest.hexdigest()
  except httpx.HTTPError as error:
    job.state = {"result": "recovery_unverified", "reason": "transport_error"}
    raise _transport_failure(
      error, "Could not read the Nextcloud version; retry recovery"
    ) from None
  if observed is not None:
    if observed == current_digest:
      return etag, True
    if not previous.conflict and (etag == previous.etag or observed in previous.uncertain):
      return etag, False
    job.state = {"result": "conflict", "reason": "unexpected_remote_version"}
    raise ValueError(
      "Nextcloud has independent changes; compare the local and remote versions"
    )
  if status == 404:
    if previous.etag is None and not previous.conflict:
      return None, False
    job.state = {"result": "conflict", "reason": "remote_missing", "http_status": status}
    raise ValueError(
      "Nextcloud resource was removed; compare the local and remote versions"
    )
  job.state = {
    "result": "recovery_unverified",
    "reason": "missing_strong_etag" if status == 200 else "http_error",
    "http_status": status,
  }
  failure = _TransientNextcloudError if status in _TRANSIENT_HTTP_FAILURES else RuntimeError
  raise failure("Could not verify a strong Nextcloud ETag; retry after checking the remote")


async def put_version(
  client: httpx.AsyncClient, url: str, job: JobModel, etag: str | None, body: bytes
) -> None:
  headers = {"Content-Type": "text/calendar; charset=utf-8"}
  if etag is None:
    headers["If-None-Match"] = "*"
  else:
    headers["If-Match"] = etag
  # Cancellation may arrive after the remote has committed the PUT.
  job.state = {"result": "transport_error", "base_etag": etag}
  status = None
  remote_etag = ""
  try:
    async with client.stream("PUT", url, content=body, headers=headers) as response:
      status = response.status_code
      remote_etag = response.headers.get("etag", "")
    if status in _PUT_SUCCESS and not is_strong_etag(remote_etag):
      remote_etag = await readback_etag(client, url, body)
  except httpx.HTTPError as error:
    # Keep an already received rejection if closing its response failed.
    if status is None or status in _PUT_SUCCESS:
      raise _transport_failure(error, "Nextcloud writeback request failed") from None
  if status == 412:
    job.state = {"result": "conflict", "http_status": status}
    raise ValueError("Nextcloud resource changed since the last known ETag")
  if status not in _PUT_SUCCESS:
    job.state = {"result": "http_error", "http_status": status}
    failure = RuntimeError
    if status in _TRANSIENT_HTTP_FAILURES:
      job.state["base_etag"] = etag
      failure = _TransientNextcloudError
    raise failure(f"Nextcloud rejected writeback with HTTP {status}")
  if not is_strong_etag(remote_etag):
    job.state = {"result": "missing_etag", "http_status": status, "base_etag": etag}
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
  graph: DAVGraph, collection: Collection, resource: Resource
) -> None:
  assert collection.block_id is not None and resource.block_id is not None
  assert resource.nextcloud is not None
  block = graph.roots[resource.block_id]
  content = await compose_resource(block, graph.uow)
  envelope = GraphContent.model_validate_json(block.content)
  envelope.nextcloud = resource.nextcloud
  parameters = WritebackParameters(
    collection_id=collection.block_id,
    resource_id=resource.block_id,
    predecessor_id=resource.nextcloud.job_id,
    content_sha256=sha256(content.text.encode()).hexdigest(),
  )
  await record_writeback(graph.uow, block, parameters, envelope)


async def record_writeback(
  uow: GraphUnitOfWork,
  block: BlockModel,
  parameters: WritebackParameters,
  envelope: GraphContent,
) -> int:
  assert uow.job_admission is not None and envelope.nextcloud is not None
  job = await JobManager.create_in_uow(
    NextcloudWriteback.type, parameters.model_dump(mode="json"), uow=uow.job_admission
  )
  assert job.id is not None
  envelope.nextcloud.job_id = job.id
  block.content = envelope.model_dump_json(exclude_none=True)
  return job.id


async def retry_writeback(job_id: int) -> int | None:
  """Append a retry for the current failed intent from an operator's bound Core."""
  async with dav_transaction("w", writeback_enabled=True) as graph:
    uow = graph.uow
    assert uow.job_admission is not None
    previous = await uow.job_admission.jobs.get(job_id)
    if (
      previous is None
      or previous.type != NextcloudWriteback.type
      or not previous.status.terminal
      or not (
        _unknown_put(previous)
        or previous.state.get("result") in {"blocked", "conflict", "recovery_unverified"}
      )
    ):
      return None
    parameters = NextcloudWriteback.validate_parameters(previous.parameters)
    block = await uow.blocks.get(parameters.resource_id, lock=True)
    if block is None or block.resolver != CALENDAR or block.storage is not None:
      return None
    envelope = GraphContent.model_validate_json(block.content)
    if envelope.nextcloud is None or envelope.nextcloud.job_id != job_id:
      return None
    parameters.predecessor_id = job_id
    return await record_writeback(uow, block, parameters, envelope)
