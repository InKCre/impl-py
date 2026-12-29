from app.business.extension import ExtensionBase
from .config import CalDAVConfig


class Extension(ExtensionBase[CalDAVConfig], ext_id="caldav", config_cls=CalDAVConfig):
  @classmethod
  def python_program(cls):
    from .program import PROGRAM

    return PROGRAM

  @classmethod
  def api_dependencies(cls):
    return []

  @classmethod
  def _register_apis(cls, router):
    from .connection import register_connection_route
    from .protocol import register_protocol

    register_connection_route(router)
    register_protocol(router)

  @classmethod
  def peer_inbounds(cls):
    from .connection import CONNECTION_INBOUND

    return (CONNECTION_INBOUND,)

  @classmethod
  def _init_resolvers(cls):
    from . import resolver  # noqa: F401

  @classmethod
  async def on_start_async(cls, app):
    await super().on_start_async(app)
    from inkcre_core.business.job import JobManager

    from .graph import migrate_legacy_graph
    from . import writeback  # noqa: F401

    await migrate_legacy_graph()
    await JobManager.sync_job_types()
