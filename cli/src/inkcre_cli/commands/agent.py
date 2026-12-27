import click

from ..command import Group, Invocation, input_options, load_input
from ..schema import request_schema


@click.group(cls=Group)
def agent():
    """管理 Agent definition；不启动对话或本机 Agent runtime。"""


list_agents = agent.list_command("/agents", "列出 Agent definition。")

get = agent.item_command("GET", "/agents", "agent_id", "读取一个 Agent definition。")


@agent.command()
@input_options
def create(inv: Invocation, schema, input_file, input_json):
    """创建 Agent definition；模型用 ai models、工具用 agent tools 发现。"""
    if schema:
        return inv.show(request_schema(inv.client, "/agents", "POST"))
    inv.show(inv.send("POST", "/agents", body=load_input(input_file, input_json)))


@agent.command()
@click.argument("agent_id", type=int)
@input_options
def update(inv: Invocation, agent_id, schema, input_file, input_json):
    """修改提交的 Agent definition 字段。"""
    if schema:
        return inv.show(request_schema(inv.client, "/agents/{agent_id}", "PATCH"))
    inv.show(inv.send("PATCH", f"/agents/{agent_id}", body=load_input(input_file, input_json)))


delete = agent.item_command("DELETE", "/agents", "agent_id", "删除 Agent definition。")

tools = agent.list_command(
    "/agent-tools",
    "列出本机已注册 Agent Tool；给定 ID 时取得完整合同，不执行工具。",
    name="tools",
    key="tool_id",
)


@click.group(cls=Group)
def ai():
    """发现 AI 模型，不混入 Agent definition 的管理范围。"""


models = ai.list_command(
    "/ai/models",
    "列出 AIModel，或读取指定 ID；不返回 Provider 的 secret config。",
    name="models",
    key="model_id",
    key_type=int,
)


@click.group("embedding-profile", cls=Group)
def embedding_profile():
    """只读发现语义检索可选的 embedding profile。"""


list_profiles = embedding_profile.list_command("/embedding-profiles", "列出 EmbeddingProfile。")

get_profile = embedding_profile.item_command(
    "GET", "/embedding-profiles", "profile_id", "读取 EmbeddingProfile。"
)
