"""Read-only access to preserved GnuCash import receipts and files."""

from uuid import UUID

from inkcre_core.business.info_base.files import FILE_RESOLVER, FileError, read_file
from inkcre_core.schemas.job import JobStatus

from .domain import fail, issue
from .graph import Data, Graph, content, resolver

MAX_UPLOAD = 64 * 1024 * 1024


async def receipt(graph: Graph, identity: int) -> Data:
  state = content(await graph.block(identity, "import"))
  phase = state.get("phase", "commit" if state.get("result") else "preview")
  saved = {"id": identity, "phase": phase, "job_id": state.get("job_id")}
  result = state.get("result" if phase == "commit" else "preview")
  if result is not None:
    return {**result, **saved, "status": "finished"}

  # Another Peer can still be processing this receipt with the old extension.
  admission = graph.uow.job_admission
  assert admission is not None
  job = await admission.jobs.get(state["job_id"]) if state.get("job_id") else None
  status = job.status if job else JobStatus.FAILED
  issues = job.state.get("issues", []) if job else []
  if status == JobStatus.FINISHED:
    status = JobStatus.FAILED
    issues = [issue("import", f"{phase} job finished without a saved result")]
  if status.terminal and not issues:
    issues = [issue("import", f"{phase} job ended with status {status}")]
  return {**saved, "status": status, "issues": issues}


async def source_bytes(graph: Graph, identity: int) -> bytes:
  receipt = await graph.node(identity, "import", prefix="source_file")
  files = receipt.targets("source_file")
  if not files:
    fail("source_file", "source file was discarded", 404)
  source = await graph.uow.blocks.get(files[0])
  if source is not None and source.resolver == FILE_RESOLVER:
    try:
      return await read_file(graph.uow, source, max_bytes=MAX_UPLOAD)
    except FileError as error:
      fail("source_file", str(error), 404)
  if source is not None and source.resolver == resolver("source_file"):
    blob = UUID(content(source)["blob_id"])
    raw = await graph.uow.storage.read_blob(blob, max_bytes=MAX_UPLOAD)
    if raw is not None:
      return raw
  fail("source_file", "source file is missing", 404)
