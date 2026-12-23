import json

from inkcre_core.business.info_base.resolver import Resolver, TextProjectionContext

from .graph import TYPES, Data, resolver


class AccountingProjection(Resolver[Data, str], rso_type=resolver("record")):
  vector_index = False

  async def _get_solved_content(self, *, refresh=False, materialize_missing=True) -> Data:
    raw = await self.get_raw_content(refresh=refresh)
    return json.loads(raw)

  async def get_label(self, *, refresh: bool = False) -> str:
    data = await self._get_solved_content(refresh=refresh)
    return str(data.get("name") or data.get("memo") or data.get("code") or self.block_id)

  async def get_text(
    self,
    *,
    context: TextProjectionContext = "default",
    refresh: bool = False,
    materialize_missing: bool = True,
  ) -> str | None:
    data = await self._get_solved_content(refresh=refresh)
    pieces = [
      str(data[key])
      for key in ("name", "code", "memo", "original_number", "number")
      if data.get(key)
    ]
    if data.get("number"):
      pieces.append(f"{data.get('series', '')}{data['number']}")
    return " ".join(pieces) or None


for _kind in TYPES:
  type(
    _kind.title().replace("_", "") + "Resolver",
    (AccountingProjection,),
    {},
    rso_type=resolver(_kind),
  )
