"""Exercise real task execution with a scripted model."""

from unittest.mock import AsyncMock

from inkcre_core.business.agent import (
  AgentManager,
  AgentRuntimeConfig,
  BoundAgentTool,
  Thread,
  ThreadState,
)
from inkcre_core.business.ai import AIManager
from inkcre_core.schemas.ai import AssistantMessage, SystemMessage, ToolChoice


def make_thread(  # noqa: PLR0913
  tools: tuple[BoundAgentTool, ...],
  *,
  runtime: AgentRuntimeConfig | None = None,
  budget: int = 10,
  model: int = 1,
  tool_choice: ToolChoice | None = "auto",
  context_window_tokens: int | None = None,
) -> Thread:
  return Thread(
    ThreadState(
      model=model,
      tools=tuple(t.definition for t in tools),
      tool_choice=tool_choice,
      max_model_calls_per_turn=budget,
      context_window_tokens=context_window_tokens,
      messages=(SystemMessage(content="system"),),
    ),
    tools,
    runtime=runtime,
  )


def script_model(monkeypatch, *replies: AssistantMessage | Exception) -> AsyncMock:
  chat = AsyncMock(side_effect=replies)
  monkeypatch.setattr(AIManager, "chat", chat)
  return chat


def install_agent(monkeypatch, chat, *, tools=(), budget=5):
  async def create_thread(agent):
    return make_thread(tools, model=agent, budget=budget)

  monkeypatch.setattr(AgentManager, "create_thread", create_thread)
  monkeypatch.setattr(AIManager, "chat", classmethod(chat))
