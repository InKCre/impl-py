"""Media fixtures written and read through real storage and Jobs."""

from inkcre_core.business.info_base.storage import StorageManager, WritableStorage
from inkcre_core.business.job import JobManager
from inkcre_core.business.organization import SUBMIT_GRAPH_TOOL
from inkcre_core.persistence.info_base.uow import graph_uow
from inkcre_core.schemas.ai import AIModelModel, AssistantMessage, ChatCapability, ToolCall
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel, FileMetadata
from inkcre_core.schemas.job import JobModel, JobStatus
from tests.database import TestSession


TEXT_CHAT = ChatCapability(
  input_modalities=("text",),
  output_modalities=("text",),
  features=("tool_calling",),
)


async def store_media(
  resolver: str, data: bytes, *, filename: str | None = None
) -> BlockModel:
  async with graph_uow() as uow:
    storage = StorageManager.from_record(await uow.storage.get(-4))
    assert isinstance(storage, WritableStorage)
    pointer = await storage.create_content(data, uow.storage)
    content = FileMetadata(filename=filename).wrap(pointer) if filename else pointer
    block = await uow.blocks.create(
      BlockForm(resolver=resolver, storage=-4, content=content)
    )
    assert block.id is not None
    return block


async def execute_job(job_type: str, parameters: dict) -> JobModel:
  return await run_job(await JobManager.create(job_type, parameters))


async def run_job(job: JobModel) -> JobModel:
  assert job.id is not None
  assert await JobManager.run(job.id)
  persisted = await JobManager.get(job.id)
  assert persisted is not None and persisted.status == JobStatus.FINISHED, persisted
  return persisted


def save_interpretation(block: int, text: str) -> AssistantMessage:
  graph = {
    "blocks": [{"id": -1, "resolver": "core.text.v1", "content": text}],
    "relations": [{"from_block_id": block, "to_block_id": -1, "content": "interpretation"}],
  }
  return AssistantMessage(
    tool_calls=(
      ToolCall(id=f"interpret-{block}", tool=SUBMIT_GRAPH_TOOL, arguments={"graph": graph}),
    )
  )


def use_text_only_model(model_id: int) -> None:
  with TestSession() as db, db.begin():
    model = db.get(AIModelModel, model_id)
    assert model is not None
    model.capabilities = (TEXT_CHAT,)
