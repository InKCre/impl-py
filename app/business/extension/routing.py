from collections.abc import AsyncIterator, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import cast
import weakref

import fastapi
from starlette.types import Lifespan


@contextmanager
def runtime_routes(
  app: fastapi.FastAPI, request: Callable[[], AsyncIterator[None]] | None = None
) -> Generator[None]:
  """Include one router without extending its lifetime beyond its mount."""
  parent = app.router
  before = parent.lifespan_context
  start = len(app.routes)
  # FastAPI copies parent dependencies at include_router. This synchronous
  # section ends before any startup work can yield to another request.
  dependencies = parent.dependencies
  if request:
    parent.dependencies = [*dependencies, fastapi.Depends(request)]
  try:
    yield
  finally:
    parent.dependencies = dependencies
    app.openapi_schema = None
    if app.middleware_stack is not None or len(app.routes) <= start:
      # A live ASGI lifespan cannot enter startup hooks. They would only hold
      # every router ever loaded. Failed publications also have nothing to start.
      parent.lifespan_context = before
    else:
      # Before startup FastAPI should still enter the router, unless withdrawn.
      included = parent.lifespan_context

      def discard(_: object) -> None:
        nonlocal included
        included = before
        if parent.lifespan_context is current:
          parent.lifespan_context = before

      mount = weakref.ref(app.routes[start], discard)

      def current(host: fastapi.FastAPI):
        registered = mount()
        if any(route is registered for route in parent.routes):
          return included(host)
        return before(host)

      parent.lifespan_context = cast(Lifespan[fastapi.FastAPI], current)


@dataclass
class ExtensionRouteMount:
  """A retained child router that can be unpublished without rebuilding the app."""

  app: fastapi.FastAPI
  router: fastapi.APIRouter
  published: bool = False

  def publish(self) -> None:
    if self.published:
      raise RuntimeError("extension routes are already published")
    with runtime_routes(self.app):
      self.app.include_router(self.router)
    self.published = True

  def unpublish(self) -> None:
    if not self.published:
      return
    # The mount may have been handed an already included router.
    self.app.router.routes[:] = [
      route
      for route in self.app.routes
      if getattr(route, "original_router", None) is not self.router
    ]
    self.router.routes.clear()
    self.app.openapi_schema = None
    self.published = False
