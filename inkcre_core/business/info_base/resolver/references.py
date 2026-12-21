"""An optional read_references() result. A hint is not a stored document."""

import pydantic


class MaterialReference(pydantic.BaseModel):
  model_config = pydantic.ConfigDict(extra="forbid", frozen=True)

  url: str = pydantic.Field(min_length=1)
  title: str | None = None
  role: str | None = None
  kind: str | None = None
  context: dict[str, str] = pydantic.Field(default_factory=dict)
