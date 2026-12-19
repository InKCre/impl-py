import typing

import fastapi

from inkcre_core.business.info_base.services import get_entity_metadata, get_entity_records
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.schemas.info_base.rest import EntitiesGetForm
from inkcre_core.libs.obsrv.main import get_logger

from .content import CONTENT_RESPONSES, content_response


ROUTER = fastapi.APIRouter(tags=["info-base"])
LOGGER = get_logger().getChild(__name__)


def relation_record(relation: RelationModel) -> dict[str, typing.Any]:
  record = relation.model_dump(mode="json", exclude={"from_", "to_"})
  return {**record, "from_block_id": relation.from_, "to_block_id": relation.to_}


@ROUTER.post("/entities/get", responses=CONTENT_RESPONSES)
async def get_entities(body: EntitiesGetForm) -> fastapi.Response:
  read = get_entity_metadata if body.content == "none" else get_entity_records
  blocks, relations = await read(
    [ref.id for ref in body.entities if ref.type == "block"],
    [ref.id for ref in body.entities if ref.type == "relation"],
  )
  results: list[dict[str, object]] = []
  for ref in body.entities:
    record = blocks.get(ref.id) if ref.type == "block" else relations.get(ref.id)
    item = ref.model_dump()
    results.append(item)
    if record is None:
      item["error"] = {"code": "not_found", "message": f"{ref.type} {ref.id} not found"}
    elif isinstance(record, RelationModel):
      item.update(relation_record(record))
    elif not isinstance(record, BlockModel):
      item.update(record._asdict())
      if item.get("file_metadata") is None:
        item.pop("file_metadata", None)
    elif body.content == "raw":
      item.update(record.model_dump(mode="json"))
    else:
      try:
        value = await record.get_hydrated_content()
      except Exception as error:
        LOGGER.exception("Block hydration failed", extra={"block_id": ref.id})
        item["error"] = {"code": "content_read_failed", "message": str(error)}
      else:
        item.update(
          record.model_dump(mode="json", exclude={"content"}), hydrated_content=value
        )
  return await content_response(results)
