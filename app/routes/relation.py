__all__ = ["ROUTER"]


import fastapi

from inkcre_core.business.info_base.services import RelationService
from inkcre_core.schemas.info_base.relation import RelationCreateForm, RelationModel
from inkcre_core.schemas.info_base.rest import RelationUpdateForm

from .validation import database_write


ROUTER = fastapi.APIRouter(
  prefix="/relations",
  tags=["relation"],
)


@ROUTER.post("")
async def create_relation(body: RelationCreateForm) -> RelationModel:
  with database_write():
    return await RelationService.create(body.from_block_id, body.to_block_id, body.content)


@ROUTER.get("/by_block/{block_id}")
async def get_relations_by_block(block_id: int) -> tuple[RelationModel, ...]:
  return await RelationService.get(block_id=block_id)


@ROUTER.patch("/{relation_id}")
async def update_relation(relation_id: int, body: RelationUpdateForm) -> dict:
  try:
    with database_write():
      updated = await RelationService.update(relation_id, **body.model_dump())
  except ValueError as error:
    raise fastapi.HTTPException(404, str(error)) from error
  return {"type": "relation", **updated.model_dump(mode="json")}


@ROUTER.delete("/{relation_id}", status_code=204)
async def delete_relation(relation_id: int) -> None:
  if not await RelationService.delete(relation_id):
    raise fastapi.HTTPException(404, f"Relation {relation_id} not found")
