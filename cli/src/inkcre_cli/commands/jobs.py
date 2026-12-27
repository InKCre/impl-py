import asyncio

import click

from ..command import (
    Group,
    Invocation,
    common,
    create_command,
    duration,
    input_options,
    paging,
    segment,
)
from ..control import async_http
from ..errors import CommandError
from ..http import AsyncCoreRESTClient


@click.group(cls=Group)
def job():
    """创建、观察和请求停止后台 Job。"""


types = job.list_command(
    "/job-types",
    "列出持久化 Job type；给出 exact ID 时读取其参数合同。",
    name="types",
    key="type_id",
)


create = create_command("job", "受理一个 Job；JSON 包含 parameters 与可选 timeout_seconds。")
job.add_command(create)


@job.command("list")
@click.option("--type", "type_id")
@click.option(
    "--status",
    type=click.Choice(["pending", "running", "finished", "failed", "timed_out", "aborted"]),
)
@paging
def list_jobs(inv: Invocation, type_id, status, limit, cursor):
    """最近的 Job，默认 20 项；cursor 由上一页返回。"""
    inv.show(
        inv.send(
            "GET",
            "/jobs",
            params={"type": type_id, "status": status, "limit": limit, "cursor": cursor},
        )
    )


get = job.item_command("GET", "/jobs", "job_id", "读取实际记录；failed Job 也是一次成功的读取。")


@job.command()
@click.argument("job_id", type=int)
@common
def abort(inv: Invocation, job_id):
    """请求 best-effort 停止；running + abort_requested 不等于已经结束。"""
    inv.show(inv.send("POST", f"/jobs/{job_id}/abort"))


@job.command()
@click.argument("job_id", type=int)
@click.option("--for", "wait_for", default="30s", show_default=True)
@common
@async_http
async def wait(inv: Invocation, client: AsyncCoreRESTClient, job_id: int, wait_for: str) -> None:
    """最多观察指定时间，终态提前返回；用尽预算不会停止远端 Job。"""
    last = None
    try:
        async with asyncio.timeout(duration(wait_for)):
            while True:
                last = await client.request("GET", f"/jobs/{job_id}")
                if last["status"] not in {"pending", "running"}:
                    break
                await asyncio.sleep(2)
    except TimeoutError:
        if last is None:
            raise CommandError("观察预算已用尽，尚未取得 Job 记录") from None
    inv.show(last)


@click.group(cls=Group)
def organization():
    """为整理创建 Job；自动行为与 Agent 的选择通过 deployment config 管理。"""


def _organize(
    inv: Invocation, kind: str, block_id: int, timeout: int | None, **options: bool
) -> None:
    parameters = {"block": block_id, **options}
    body = {"type": kind, "parameters": parameters, "timeout_seconds": timeout}
    inv.show(inv.send("POST", "/jobs", body=body, selectors={"parameters": "block_id"}))


@organization.command()
@click.argument("block_id", type=int)
@click.option("--timeout-seconds", type=click.IntRange(min=1))
@common
def ruminate(inv: Invocation, block_id: int, timeout_seconds: int | None) -> None:
    """为一个 Block 派发 explicit rumination Job，不直接调用 Peer inbound。"""
    _organize(inv, "core.organization.rumination.explicit.v1", block_id, timeout_seconds)


@organization.command()
@click.argument("block_id", type=int)
@click.option(
    "--recompute", is_flag=True, help="刷新忠实文本并重算已有媒体解读，建立 edited 修订链。"
)
@click.option("--timeout-seconds", type=click.IntRange(min=1))
@common
def interpret(inv: Invocation, block_id: int, recompute: bool, timeout_seconds: int | None) -> None:
    """为一个媒体 Block 派发 explicit media interpretation Job，不直接调用 Peer inbound。"""
    _organize(
        inv,
        "core.organization.media_interpretation.explicit.v1",
        block_id,
        timeout_seconds,
        recompute=recompute,
    )


@click.group(cls=Group)
def cron():
    """配置服务端定期派发的 Job 模板；CLI 不运行 scheduler。"""


list_crons = cron.list_command("/crons", "列出 Cron。")

get_cron = cron.item_command("GET", "/crons", "cron_id", "读取一个 Cron。")


def _cron_parameters(inv: Invocation, job_type: str) -> tuple[str, dict]:
    owner = inv.send("GET", "/job-types/" + segment(job_type))
    return "job_parameters", owner["parameters_schema"]


@cron.command("create")
@click.option("--job-type", required=True)
@input_options
def create_cron(inv: Invocation, job_type: str) -> None:
    """创建五字段 UNIX Cron；时区来自 deployment config。"""
    inv.submit(
        "POST",
        "/crons",
        owner=lambda: _cron_parameters(inv, job_type),
        job_type=("--job-type", job_type),
    )


@cron.command("update")
@click.argument("cron_id", type=int)
@click.option("--job-type", help="同时替换 Job type；--schema 据此投影参数")
@input_options
def update_cron(inv: Invocation, cron_id: int, job_type: str | None) -> None:
    """修改提交的 Cron 字段；省略字段保持。"""

    def contract() -> tuple[str, dict]:
        selected = job_type or inv.send("GET", f"/crons/{cron_id}")["job_type"]
        return _cron_parameters(inv, selected)

    fields = {"job_type": ("--job-type", job_type)} if job_type else {}
    inv.submit("PATCH", "/crons/{cron_id}", ids={"cron_id": cron_id}, owner=contract, **fields)


delete_cron = cron.item_command(
    "DELETE", "/crons", "cron_id", "删除 Cron 模板，不删除已经创建的 Job。"
)


@cron.command()
@click.argument("cron_id", type=int)
@common
def enable(inv: Invocation, cron_id):
    """启用未来的定期派发。"""
    inv.show(inv.send("PATCH", f"/crons/{cron_id}", body={"enabled": True}))


@cron.command()
@click.argument("cron_id", type=int)
@common
def disable(inv: Invocation, cron_id):
    """停止未来的定期派发，不取消已经创建的 Job。"""
    inv.show(inv.send("PATCH", f"/crons/{cron_id}", body={"enabled": False}))


@cron.command()
@click.argument("cron_id", type=int)
@common
def run(inv: Invocation, cron_id):
    """从模板立即派发一次 Job，不改变定期进度。"""
    inv.show(inv.send("POST", f"/crons/{cron_id}/run"))
