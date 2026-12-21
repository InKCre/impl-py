"""Exercise real tool binding, execution and persistence with a scripted model."""

from inkcre_core.business.agent import (
  AgentManager,
  AgentRuntimeConfig,
  InMemoryThreadPersistenceBackend,
  Thread,
  ThreadState,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import SystemMessage


def install_agent(monkeypatch, chat, *, tools=(), budget=5, extensions=()):
  async def create_thread(agent):
    backend = InMemoryThreadPersistenceBackend()
    bound = AgentManager._bind_tools(tools)
    tid, state = await backend.create(
      ThreadState(
        model=agent,
        tools=tuple(t.definition for t in bound),
        tool_choice="auto",
        max_model_calls_per_turn=budget,
        messages=(SystemMessage(content="sys"),),
      )
    )
    return Thread(
      tid, state, backend, bound, runtime=AgentRuntimeConfig(extensions=extensions)
    )

  monkeypatch.setattr(AgentManager, "create_thread", create_thread)
  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
