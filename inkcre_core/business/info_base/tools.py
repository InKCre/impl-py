import typing

import pydantic

from inkcre_core.business.agent import AgentManager
from inkcre_core.business.agent.projection import project_json
from inkcre_core.libs.obsrv.telemetry import emit_event
from inkcre_core.schemas.ai import JSONValue
from inkcre_core.schemas.pagination import SEARCH_PAGE_SIZE
from inkcre_core.schemas.info_base.block import BlockModel
from inkcre_core.schemas.info_base.relation import RelationModel
from inkcre_core.business.feature_retrieval import retrieve_features
from inkcre_core.schemas.feature_retrieval import FeatureQuery

from inkcre_core.business.retrieval import split_ref

from .main import InfoBaseManager

RETRIEVE_TOOL = "retrieve"
GET_ENTITIES_TOOL = "get_entities"


class EntityReference(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  type: typing.Literal["block", "relation"]
  id: int


class GetEntitiesInput(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  entities: tuple[EntityReference, ...] = pydantic.Field(
    default=(), max_length=SEARCH_PAGE_SIZE
  )
  random_count: int = pydantic.Field(default=1, ge=1, le=SEARCH_PAGE_SIZE)

  @pydantic.model_validator(mode="after")
  def validate_selection(self) -> typing.Self:
    if self.entities and self.random_count != 1:
      raise ValueError("random_count only applies when entities is empty")
    return self


@AgentManager.tool(
  RETRIEVE_TOOL,
  description=(
    "Search lexical, semantic and media features with fused scores and reasons. "
    "Use reference for an image, sound or block, target=media for text to image. "
    "Semantic may call a metered provider. "
    "Pass next_cursor as cursor to continue. For all matches of a grouped target "
    "use its Block ID as evidence_for in a separate unfiltered lexical query."
  ),
)
async def retrieve(input: FeatureQuery) -> JSONValue:
  result = await retrieve_features(input)
  for feature in input.features:
    refs = [
      split_ref(item.entity)
      for item in result.items
      if any(
        reason.kind == "feature" and reason.feature == feature for reason in item.reasons
      )
    ]
    emit_event(
      "inkcre.retrieval.candidates",
      {
        "inkcre.retrieval.method": feature,
        "inkcre.entity.block_ids": tuple(key for kind, key in refs if kind == "block"),
        "inkcre.entity.relation_ids": tuple(
          key for kind, key in refs if kind == "relation"
        ),
        "inkcre.retrieval.candidate_count": len(refs),
      },
    )
  return project_json(result.model_dump(mode="json", exclude_none=True, by_alias=True))


@AgentManager.tool(
  GET_ENTITIES_TOOL,
  description=(
    "Read persisted Blocks or Relations without resolving content. "
    "Null may indicate an incorrect entity type."
  ),
)
async def get_entities(input: GetEntitiesInput) -> JSONValue:
  result = await InfoBaseManager.get_entities(
    tuple((reference.type, reference.id) for reference in input.entities),
    random_count=input.random_count,
  )
  emit_event(
    "inkcre.entity.read",
    {
      "inkcre.entity.read.kind": "persisted",
      "inkcre.entity.block_ids": tuple(
        entity.id
        for entity in result
        if isinstance(entity, BlockModel) and entity.id is not None
      ),
      "inkcre.entity.relation_ids": tuple(
        entity.id
        for entity in result
        if isinstance(entity, RelationModel) and entity.id is not None
      ),
      "inkcre.entity.read.count": sum(entity is not None for entity in result),
    },
  )
  return project_json(result)
