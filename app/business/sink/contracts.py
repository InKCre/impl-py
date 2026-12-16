import typing

import pydantic


ContentMode: typing.TypeAlias = typing.Literal["raw", "hydrated", "solved"]


class ResolverMethodCall(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  method: str
  arguments: dict[str, object] = pydantic.Field(default_factory=dict)


class LexicalSourceScope(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  block: int
  options: dict[str, object] = pydantic.Field(default_factory=dict)
