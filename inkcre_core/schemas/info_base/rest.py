import typing

import pydantic

from inkcre_core.schemas.graph_navigation_retrieval import (
  GraphComponentsForm as GraphComponentsForm,
  GraphPathForm as GraphPathForm,
)
from inkcre_core.schemas.patch import MISSING, Omittable


class EntityReference(pydantic.BaseModel, extra="forbid"):
  type: typing.Literal["block", "relation"]
  id: int


class EntitiesGetForm(pydantic.BaseModel, extra="forbid"):
  entities: list[EntityReference]
  content: typing.Literal["none", "raw", "hydrated"] = "raw"


class BlockUpdateForm(pydantic.BaseModel, extra="forbid"):
  content: Omittable[str] = MISSING
  resolver: Omittable[str] = MISSING
  storage: Omittable[int | None] = MISSING


class RelationUpdateForm(pydantic.BaseModel, extra="forbid"):
  from_block_id: Omittable[int] = MISSING
  to_block_id: Omittable[int] = MISSING
  content: Omittable[str] = MISSING
