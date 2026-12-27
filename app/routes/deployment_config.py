__all__ = ["ROUTER"]

import fastapi
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from inkcre_core.business.deployment_config import (
  DeploymentConfigManager,
  DeploymentConfigService,
  DeploymentConfigNotFoundError,
  UnknownDeploymentConfigSchemaError,
)
from inkcre_core.schemas.deployment_config import (
  DeploymentConfigKey,
  DeploymentConfigReplaceForm,
  DeploymentConfigView,
)
from .validation import PageLimit, deleted, found, http_error, page, request_input


class _ConfigRoute(APIRoute):
  def get_route_handler(self):
    handle = super().get_route_handler()

    async def without_config_input(request: fastapi.Request) -> fastapi.Response:
      try:
        return await handle(request)
      except RequestValidationError as error:
        # Dynamic config and request-envelope errors can both carry credentials.
        raise RequestValidationError(
          [
            {key: value for key, value in detail.items() if key not in ("input", "ctx")}
            for detail in error.errors()
          ]
        ) from None

    return without_config_input


ROUTER = fastapi.APIRouter(tags=["config"], route_class=_ConfigRoute)


@ROUTER.get("/configs")
async def list_configs(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page(
    "configs", await DeploymentConfigService.list_configs(limit=limit, cursor=cursor)
  )


@ROUTER.get("/config-schemas")
def list_config_schemas(
  limit: PageLimit = None, cursor: str | None = None
) -> dict[str, object]:
  return page("schemas", DeploymentConfigManager.list_schemas(limit=limit, cursor=cursor))


@ROUTER.get("/config-schemas/{schema_id}")
def get_config_schema(schema_id: str) -> dict:
  with http_error(404, UnknownDeploymentConfigSchemaError):
    return DeploymentConfigManager.get_schema(schema_id)


@ROUTER.get("/configs/{key}", response_model_by_alias=True)
async def get_config(key: DeploymentConfigKey) -> DeploymentConfigView:
  return found(
    await DeploymentConfigService.read(key), f"Deployment config {key!r} not found"
  )


@ROUTER.put("/configs/{key}", response_model_by_alias=True)
async def replace_config(
  key: DeploymentConfigKey,
  body: DeploymentConfigReplaceForm,
  response: fastapi.Response,
) -> DeploymentConfigView:
  with http_error(422, UnknownDeploymentConfigSchemaError), request_input("value"):
    result, created = await DeploymentConfigService.replace_with_status(
      key, body.schema_id, body.value
    )
  response.status_code = 201 if created else 200
  return result


@ROUTER.patch("/configs/{key}", response_model_by_alias=True)
async def patch_config(
  key: DeploymentConfigKey,
  body: dict[str, object] = fastapi.Body(...),
) -> DeploymentConfigView:
  with (
    http_error(404, DeploymentConfigNotFoundError),
    http_error(409, UnknownDeploymentConfigSchemaError),
    request_input(),
  ):
    return await DeploymentConfigService.patch(key, body)


@ROUTER.delete("/configs/{key}", status_code=204)
async def delete_config(key: str) -> None:
  deleted(await DeploymentConfigService.delete(key), f"Deployment config {key!r} not found")
