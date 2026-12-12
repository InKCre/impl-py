import typing

import pydantic

from inkcre_core.business.info_base.main import RetrievalMode as RetrievalMode

ContentMode: typing.TypeAlias = typing.Literal["raw", "hydrated", "solved"]


class ResolverMethodCall(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  method: str
  arguments: dict[str, typing.Any] = pydantic.Field(default_factory=dict)


class LexicalSourceScope(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  options: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
