"""Durable admission and atomic execution of GnuCash imports."""

from typing import Literal

from pydantic import Field

from inkcre_core.business.job import JobHandler, JobManager
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.job import JobModel, JobStatus

from . import gnucash
from .domain import ID, Input, Problem, fail, issue
from .graph import PREFIX, Data, Graph, content

type Phase = Literal["preview", "commit"]


class CommitOptions(Input):
  rates: gnucash.Rates = Field(default_factory=dict)


class ImportParameters(CommitOptions):
  receipt_id: ID
  phase: Phase


class GnuCashImport(
  JobHandler[ImportParameters],
  job_type="inkcre.accounting.gnucash-import.v1",
  description="Inspect or atomically apply a GnuCash XML v2 import",
  default_timeout_seconds=1200,
):
  @classmethod
  async def can_handle(cls, parameters: ImportParameters) -> bool:
    return True

  @classmethod
  async def handle(cls, job: JobModel, parameters: ImportParameters) -> None:
    identity = parameters.receipt_id
    try:
      async with graph_uow() as uow:
        graph = Graph(uow)
        await graph.lock(f"import-work:{identity}")
        receipt = await gnucash.receipt_node(graph, identity)
        if content(receipt.block).get("job_id") != job.id:
          job.state = {"result": "superseded"}
          return
        if parameters.phase == "preview":
          await gnucash.inspect_preview(graph, receipt)
        else:
          await gnucash.commit(graph, receipt, parameters.rates)
    except Problem as error:
      job.state = {"issues": error.issues}
      raise RuntimeError("GnuCash import rejected; see job issues") from error


def _phase(state: Data) -> Phase:
  return state.get("phase", "commit" if state.get("result") else "preview")


def status(identity: int, state: Data, job: JobModel | None) -> Data:
  phase = _phase(state)
  receipt = {"id": identity, "phase": phase, "job_id": state.get("job_id")}
  result = state.get("result" if phase == "commit" else "preview")
  if result is not None:
    return {**result, **receipt, "status": "finished"}
  job_status = job.status if job is not None else JobStatus.FAILED
  issues = (job.state if job is not None else {}).get("issues", [])
  if job_status == JobStatus.FINISHED:
    job_status = JobStatus.FAILED
    issues = [issue("import", f"{phase} job finished without a saved result")]
  if job_status.terminal and not issues:
    issues = [
      issue("import", f"{phase} job ended with status {job_status}; retry the import")
    ]
  return {**receipt, "status": job_status, "issues": issues}


async def current(graph: Graph, identity: int) -> Data:
  state = content(await graph.block(identity, "import"))
  admission = graph.uow.job_admission
  assert admission is not None
  job = await admission.jobs.get(state["job_id"]) if state.get("job_id") else None
  return status(identity, state, job)


async def enqueue(
  graph: Graph,
  identity: int,
  *,
  action: Literal["preview", "commit", "retry"],
  rates: dict[str, str] | None = None,
) -> Data:
  admission = graph.uow.job_admission
  assert admission is not None
  # Acquire this before reading the receipt so an already committed outcome wins.
  can_retry = action == "retry" and await admission.jobs.try_admission_lock(
    PREFIX + f"import-work:{identity}"
  )
  receipt = await graph.block(identity, "import")
  state = content(receipt)
  previous = await admission.jobs.get(state["job_id"]) if state.get("job_id") else None
  phase = _phase(state) if action == "retry" else action
  same_phase = phase == state.get("phase")
  previous_rates = (
    previous.parameters["rates"] if previous is not None and same_phase else {}
  )
  if phase == "commit" and state.get("preview") is None:
    fail("import", "preview must finish before committing", 409)
  if phase == "preview" and rates:
    fail("rates", "rates can only be supplied for commit", 422)
  completed = state.get("result" if phase == "commit" else "preview")
  if completed is not None:
    if phase == "commit" and rates is not None and rates != state.get("commit_rates", {}):
      fail("rates", "this import was already committed with different rates", 409)
    return status(identity, state, previous)
  if (
    previous is not None
    and same_phase
    and (not can_retry or previous.status == JobStatus.PENDING)
  ):
    if rates is not None and rates != previous_rates:
      fail(
        "rates", "this attempt already has different rates; use retry after it stops", 409
      )
    return status(identity, state, previous)
  parameters = ImportParameters(
    receipt_id=identity, phase=phase, rates=previous_rates if rates is None else rates
  )
  job = await JobManager.create_in_uow(
    GnuCashImport.type, parameters.model_dump(mode="json"), uow=admission
  )
  state = {**state, "phase": phase, "job_id": job.id}
  await graph.write(receipt, state)
  return status(identity, state, job)
