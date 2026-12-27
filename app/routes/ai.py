import fastapi

from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import AIModelModel

from .validation import PageLimit, found, page


ROUTER = fastapi.APIRouter(prefix="/ai", tags=["ai"])


@ROUTER.get("/models")
async def list_ai_models(
  limit: PageLimit = None, cursor: int | None = None
) -> dict[str, object]:
  return page("models", await AIManager.list_models(limit=limit, cursor=cursor))


@ROUTER.get("/models/{model_id}")
async def get_ai_model(model_id: int) -> AIModelModel:
  return found(await AIManager.get_model(model_id), f"AI model {model_id} not found")
