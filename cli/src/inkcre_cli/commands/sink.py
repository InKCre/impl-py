import click

from ..command import Command, Group, Invocation, common, create_command, input_options, segment
from ..schema import request_schema


@click.group(cls=Group)
def sink():
    """管理 deployment Sink type 与当前 Peer 上的实例生命周期。"""


@sink.command()
@common
def types(inv: Invocation):
    """列出当前 Core 注册的 Sink type。"""
    inv.show(inv.send("GET", "/sink-types"))


@sink.command("list")
@common
def list_sinks(inv: Invocation):
    """列出 deployment 的 Sink 实例。"""
    inv.show(inv.send("GET", "/sinks"))


get = sink.item_command("GET", "/sinks", "sink_id", "读取 Sink 及配置，可能含密钥。")


create = create_command("sink", "创建 Sink；JSON 包含 nickname 与该 type 的 config。")
sink.add_command(create)


@click.group(cls=Group)
def config():
    """读取或完整替换一个 Sink 的 config。"""


@config.command("get")
@click.argument("sink_id", type=int)
@common
def get_config(inv: Invocation, sink_id):
    """读取当前配置，可能含密钥。"""
    inv.show(inv.send("GET", f"/sinks/{sink_id}")["config"])


@config.command("replace")
@click.argument("sink_id", type=int)
@input_options
def replace_config(inv: Invocation, sink_id: int) -> None:
    """按 Sink type 合同完整替换 config。"""
    if inv.schema:
        record = inv.send("GET", f"/sinks/{sink_id}")
        owner = inv.send("GET", "/sink-types/" + segment(record["type"]))
        return inv.show(owner["config_schema"])
    inv.show(
        inv.send(
            "PUT",
            f"/sinks/{sink_id}/config",
            body=inv.body(),
        )
    )


sink.add_command(config)


@sink.command()
@click.argument("sink_id", type=int)
@common
def enable(inv: Invocation, sink_id):
    """在当前连接的 Peer 上启用实例。"""
    inv.show(inv.send("POST", f"/sinks/{sink_id}/enable"))


@sink.command()
@click.argument("sink_id", type=int)
@common
def disable(inv: Invocation, sink_id):
    """在当前连接的 Peer 上禁用实例，不取消已领取 Job。"""
    inv.show(inv.send("POST", f"/sinks/{sink_id}/disable"))


delete = sink.item_command("DELETE", "/sinks", "sink_id", "删除已禁用的 Sink 实例。")


@click.command(cls=Command)
@click.argument("question", required=False)
@click.option("--sink", "sink_id", required=True, type=int)
@click.option("--timeout-seconds", type=click.IntRange(min=1))
@click.option("--schema", is_flag=True, help="只查询当前启用实例的输入合同")
@common
def query(inv: Invocation, question, sink_id, timeout_seconds, schema):
    """交给已启用的问答入口，用 job wait 或 job get 查看结果。

    入口绑定的 Agent 需允许 submit_query_result。用 agent tools 查看工具。
    """
    route = f"/sinks/{sink_id}/query"
    if schema:
        return inv.show(request_schema(inv.client, route, "POST"))
    if question is None:
        raise click.UsageError("QUESTION 是必需的；或使用 --schema")
    inv.show(
        inv.send(
            "POST",
            route,
            body={"query": question, "timeout_seconds": timeout_seconds},
            selectors={"query": "QUESTION", "timeout_seconds": "--timeout-seconds"},
        )
    )
