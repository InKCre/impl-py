import asyncio

import click

from ..command import Group, Invocation, common, duration, segment
from ..control import async_http
from ..errors import CommandError
from ..http import AsyncCoreRESTClient


@click.group(cls=Group)
def peer():
    """读取 Peer 记录；wake 只针对已配置的 HTTP connection。"""


list_peers = peer.list_command(
    "/peers", "lease_active 来自数据库时间，不等于所有 capability 可用。"
)


@peer.command()
@click.argument("peer_id", default="self")
@common
def get(inv: Invocation, peer_id):
    """按 UUID 读取 Peer 及配置，可能含密钥。self 指接入 Peer。"""
    inv.show(inv.send("GET", "/peers/" + segment(peer_id)))


@peer.command()
@click.option("--for", "wait_for", default="30s", show_default=True)
@common
@async_http
async def wake(inv: Invocation, client: AsyncCoreRESTClient, wait_for: str) -> None:
    """在有界时间内请求当前 connection 的 /readyz；不发现或猜测其它 Peer 地址。"""
    last_error = None
    try:
        async with asyncio.timeout(duration(wait_for)):
            while True:
                try:
                    ready = await client.request("GET", "/readyz", authenticated=False)
                    break
                except CommandError as error:
                    if error.status != 503:
                        raise
                    last_error = error
                await asyncio.sleep(2)
    except TimeoutError:
        if last_error:
            raise last_error from None
        raise CommandError("唤醒观察预算已用尽，尚未取得就绪响应") from None
    inv.show({"endpoint": client.base_url, "readyz": ready})
