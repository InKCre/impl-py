"""Compose the SDK catalog from owner-local Agent Tool definitions."""

from collections.abc import Mapping
from functools import cache
from types import MappingProxyType

from .contracts import AgentToolRegistration, DuplicateAgentToolRegistrationError


@cache
def core_agent_tools() -> Mapping[str, AgentToolRegistration]:
  from inkcre_core.business.graph_navigation_retrieval import tools as graph
  from inkcre_core.business.info_base import tools as info_base
  from inkcre_core.business.info_base.resolver import tools as resolver
  from inkcre_core.business.organization import tools as organization

  catalog: dict[str, AgentToolRegistration] = {}
  for owner in (graph, info_base, resolver, organization):
    for tool in owner.AGENT_TOOLS:
      if tool.tool_id in catalog:
        raise DuplicateAgentToolRegistrationError(
          f"Core Agent Tool {tool.tool_id!r} is defined more than once"
        )
      catalog[tool.tool_id] = tool
  return MappingProxyType(catalog)


def register_core_agent_tools() -> None:
  """Warm the SDK catalog for callers of the legacy bootstrap API."""
  core_agent_tools()
