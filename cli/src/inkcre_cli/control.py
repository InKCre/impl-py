"""有截止时间的 HTTP 操作和扩展管理请求的重载等待。"""

import asyncio
import socket
import time
from asyncio import sleep
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from functools import wraps
from threading import Thread
from typing import Any, Concatenate

import httpx

from .command import Invocation
from .errors import CommandError
from .http import AsyncCoreRESTClient

DEFAULT_BUDGET = 120
PAUSED = "The Peer is paused while its Python environment is being applied"


class WriteOutcomeUnknown(CommandError):
    def __init__(self, reason: str, *, status: int | None = None):
        self.reason = reason
        super().__init__(f"写入结果未确认，请先查询当前状态（{reason}）", status=status)


class _ControlLoop(asyncio.SelectorEventLoop):
    async def getaddrinfo(self, host, port, *, family=0, type=0, proto=0, flags=0):
        # 系统 DNS 无法取消。独立线程让关闭事件循环时也服从 HTTP 截止时间。
        lookup = Future()

        def resolve() -> None:
            if lookup.set_running_or_notify_cancel():
                try:
                    result = socket.getaddrinfo(host, port, family, type, proto, flags)
                except Exception as error:
                    lookup.set_exception(error)
                else:
                    lookup.set_result(result)

        Thread(target=resolve, daemon=True).start()
        return await asyncio.wrap_future(lookup)


def async_http[**P, R](
    command: Callable[Concatenate[Invocation, AsyncCoreRESTClient, P], Awaitable[R]],
) -> Callable[Concatenate[Invocation, P], R]:
    @wraps(command)
    def invoke(inv: Invocation, *args: P.args, **kwargs: P.kwargs) -> R:
        async def run() -> R:
            async with httpx.AsyncClient(timeout=30) as transport:
                client = AsyncCoreRESTClient(inv.selected_connection, transport)
                return await command(inv, client, *args, **kwargs)

        return asyncio.run(run(), loop_factory=_ControlLoop)

    return invoke


def _retry_runtime(error: CommandError) -> bool:
    return (
        error.status == 503
        and (
            error.detail == "Peer runtime is not ready"
            or error.detail == "Peer execution is paused for Python environment application"
            or (
                isinstance(error.detail, str)
                and error.detail.startswith("Peer ")
                and error.detail.endswith(" is unavailable for extension management")
            )
        )
    ) or (error.status == 409 and error.detail == PAUSED)


async def control(
    client: AsyncCoreRESTClient,
    method: str,
    path: str,
    *,
    deadline: float | None = None,
    read_only: bool = False,
    timeout: float | None = 30,
    retry: bool = True,
    **kwargs: Any,
) -> Any:
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_BUDGET
    read_only = read_only or method == "GET"
    backoff = 1.0
    last_error: CommandError | httpx.RequestError | None = None
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            async with asyncio.timeout(remaining):
                result = await client.request(
                    method, path, timeout=min(timeout or remaining, remaining), **kwargs
                )
            if time.monotonic() >= deadline:
                raise TimeoutError
            return result
        except TimeoutError as error:
            if not read_only:
                raise WriteOutcomeUnknown("已达到等待上限") from error
            raise CommandError("已达到等待上限") from error
        except CommandError as error:
            rejected = _retry_runtime(error)
            if not retry or not (rejected or (read_only and error.status in {500, 502, 503, 504})):
                if not read_only and not rejected and error.status is not None:
                    if 200 <= error.status < 300 or error.status >= 500:
                        raise WriteOutcomeUnknown(str(error), status=error.status) from error
                raise
            last_error, delay = error, error.retry_after
        except httpx.RequestError as error:
            not_connected = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
            if not retry or not (
                not_connected or (read_only and isinstance(error, httpx.TransportError))
            ):
                if not read_only and not not_connected:
                    raise WriteOutcomeUnknown(str(error)) from error
                raise
            last_error, delay = error, None
        if delay is None:
            delay, backoff = backoff, min(backoff * 2, 5.0)
        delay = max(delay, 0.5)
        if time.monotonic() + delay >= deadline:
            break
        await sleep(delay)

    if last_error is None:
        raise CommandError("已达到等待上限")
    status = last_error.status if isinstance(last_error, CommandError) else None
    raise CommandError(
        f"等待超时，Peer 运行时重载未完成或仍不可达（最后响应：{last_error}）",
        status=status,
    ) from last_error
