__all__ = ["ROUTER"]

import fastapi
from inkcre_core.business.info_base.services import BlockService
from inkcre_core.schemas.info_base.block import BlockForm, BlockModel
from inkcre_core.schemas.info_base.rest import BlockUpdateForm
from .validation import database_write, deleted, found, http_error

ROUTER = fastapi.APIRouter(
  prefix="/blocks",
  tags=["block"],
)


ROUTER.get("/recent")(BlockService.get_recent)


@ROUTER.get("/{block_id}")
async def get_block_by_id(block_id: int) -> BlockModel:
  return found(await BlockService.get(block_id), f"Block with id {block_id} not found.")


@ROUTER.post("")
async def create_block(
  body: BlockForm,
  response: fastapi.Response,
) -> BlockModel:
  """创建块"""
  with database_write():
    body = await BlockService.create(body)

  response.status_code = 201
  return body


@ROUTER.patch("/{block_id}")
async def edit_block(
  block_id: int,
  body: BlockUpdateForm,
) -> dict:
  """编辑块（部分更新），只更新请求中提供的字段。"""
  with (
    http_error(404, ValueError, detail=f"Block with id {block_id} not found."),
    database_write(),
  ):
    updated = await BlockService.edit_block(block_id, **body.model_dump())
  return {"type": "block", **updated.model_dump(mode="json")}


@ROUTER.delete("/{block_id}", status_code=204)
async def delete_block(block_id: int) -> None:
  deleted(await BlockService.delete(block_id), f"Block {block_id} not found")
