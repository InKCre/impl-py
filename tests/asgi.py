"""In-process clients for tests that mount only the routers under test."""

from fastapi import APIRouter, FastAPI
import httpx


def router_client(
  *routers: APIRouter, base_url: str = "http://test", raise_app_exceptions: bool = True
) -> httpx.AsyncClient:
  app = FastAPI()
  for router in routers:
    app.include_router(router)
  return httpx.AsyncClient(
    transport=httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions),
    base_url=base_url,
  )


def peer_headers() -> dict[str, str]:
  from app.middleware import create_peer_jwt
  from app.settings import settings

  return {"Authorization": f"Bearer {create_peer_jwt(settings.jwt_secret)}"}
