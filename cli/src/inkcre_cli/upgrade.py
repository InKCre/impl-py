"""Extension 选择和启停的等待与故障恢复。"""

import asyncio
import shlex
import time
from asyncio import sleep
from collections.abc import Callable
from typing import Any

import httpx

from .command import Invocation
from .control import DEFAULT_BUDGET, PAUSED, WriteOutcomeUnknown, control
from .errors import CommandError
from .http import AsyncCoreRESTClient

IN_PROGRESS = {"downloading", "applying", "restarting"}
POLL_SECONDS = 2.0


async def status(
    client: AsyncCoreRESTClient,
    path: str,
    coordinate: str | None,
    peer: str | None = None,
    *,
    deadline: float | None = None,
    retry: bool = True,
) -> dict:
    if peer is not None:
        return await control(
            client,
            "GET",
            path + "/status",
            params={"route_to_peer": peer},
            deadline=deadline,
            retry=retry,
        )
    return await control(
        client,
        "POST",
        "/extension-management/v2",
        body={"action": "status", "extension": coordinate},
        read_only=True,
        deadline=deadline,
        retry=retry,
    )


def status_row(result: dict, coordinate: str) -> dict | None:
    return next((row for row in result["extensions"] if row["name"] == coordinate), None)


async def wait_to_poll(deadline: float, reason: str) -> None:
    if time.monotonic() + POLL_SECONDS >= deadline:
        raise CommandError(f"等待超时，{reason}")
    await sleep(POLL_SECONDS)


async def enable(
    client: AsyncCoreRESTClient,
    path: str,
    coordinate: str,
    peer: str | None,
    *,
    deadline: float | None = None,
) -> Any:
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_BUDGET
    while True:
        try:
            return await control(
                client,
                "POST",
                path + "/enable",
                params={"route_to_peer": peer},
                deadline=deadline,
            )
        except CommandError as error:
            if error.status != 409 or "is selected but absent from this Peer" not in str(error):
                raise
            result = await status(client, path, coordinate, peer, deadline=deadline)
            row = status_row(result, coordinate)
            if not row or row["operation"] not in IN_PROGRESS:
                raise
            while row and row["operation"] in IN_PROGRESS:
                await wait_to_poll(deadline, "扩展安装尚未完成")
                result = await status(client, path, coordinate, peer, deadline=deadline)
                row = status_row(result, coordinate)
            if not row or row["operation"] == "failed":
                raise CommandError((row or {}).get("error") or error.detail) from error
            if row["running"] and row["loaded_version"] == row["version"] and not row["error"]:
                return result


class Upgrade:
    def __init__(
        self,
        inv: Invocation,
        client: AsyncCoreRESTClient,
        path: str,
        coordinate: str,
        version: str,
        *,
        source_repository: str | None,
        registry: bool,
        peer: str | None,
        budget: int,
    ):
        self.inv = inv
        self.client = client
        self.path = path
        self.coordinate = coordinate
        self.version = version
        self.source_repository = source_repository
        self.registry = registry
        self.peer = peer
        self.deadline = time.monotonic() + budget
        self.row: dict | None = None
        self.was_enabled = False
        self.target_source: str | None = None
        self.selection_known = False

    async def read(self, *, retry: bool = True, deadline: float | None = None) -> dict | None:
        result = await status(
            self.client,
            self.path,
            self.coordinate,
            self.peer,
            deadline=self.deadline if deadline is None else deadline,
            retry=retry,
        )
        self.row = status_row(result, self.coordinate)
        return self.row

    def require_selection(self, row: dict | None) -> dict:
        if row is None or row["distribution"] is None:
            raise CommandError(f"目标 Peer 尚未选择 {self.coordinate}")
        return row

    def is_target(self, row: dict) -> bool:
        return row["version"] == self.version and row.get("source_repository") == self.target_source

    async def run(self) -> dict:
        step = "读取当前状态"
        try:
            observed = await self.read()
            self.selection_known = True
            row = self.require_selection(observed)
            previous = row["version"]
            self.was_enabled = row["enabled"]
            if not self.registry:
                self.target_source = (
                    row.get("source_repository")
                    if self.source_repository is None
                    else self.source_repository
                )
            if self.is_target(row):
                return {"changed": False, "detail": "版本与来源已一致，没有变化", "status": row}

            body = {"distribution": row["distribution"], "version": self.version}
            if self.registry or self.source_repository is not None:
                body["source_repository"] = self.target_source
            if self.was_enabled:
                step = "停用"
                await self.wait_for(
                    "disable",
                    lambda row: not row["enabled"] and not row["running"],
                    check_error=False,
                )
            step = "选择"
            await self.wait_for(
                "selection",
                lambda row: (
                    self.is_target(row) and not row["enabled"] and not row["restart_required"]
                ),
                body=body,
            )
            if self.was_enabled:
                step = "启用"
                await self.wait_for(
                    "enable",
                    lambda row: (
                        self.is_target(row)
                        and row["enabled"]
                        and row["running"]
                        and row["loaded_version"] == self.version
                    ),
                )
        except (CommandError, httpx.RequestError, asyncio.CancelledError) as error:
            interrupted = isinstance(error, asyncio.CancelledError)
            detail = "被中断" if interrupted else str(error)
            raise CommandError(
                await self.report(step, detail),
                status=error.status if isinstance(error, CommandError) else None,
                exit_code=130 if interrupted else 1,
            ) from error
        return {"changed": True, "previous_version": previous, "status": self.row}

    async def change(self, action: str, *, body: dict | None = None) -> str | None:
        """响应中断时只查状态，避免重复提交可能已执行的操作。"""
        try:
            if action == "enable":
                result = await enable(
                    self.client, self.path, self.coordinate, self.peer, deadline=self.deadline
                )
            else:
                result = await control(
                    self.client,
                    "POST",
                    self.path + "/" + action,
                    params={"route_to_peer": self.peer},
                    body=body,
                    deadline=self.deadline,
                    timeout=None,
                )
            self.row = status_row(result, self.coordinate)
        except WriteOutcomeUnknown as error:
            return error.reason
        return None

    async def wait_for(
        self,
        action: str,
        done: Callable[[dict], bool],
        *,
        body: dict | None = None,
        check_error: bool = True,
    ) -> None:
        outcome = await self.change(action, body=body)
        while True:
            row = self.require_selection(await self.read())
            if row["operation"] not in IN_PROGRESS:
                if check_error and row["error"]:
                    raise CommandError(row["error"])
                if (not check_error or not row["operation"]) and done(row):
                    return
            reason = "未确认目标状态"
            if outcome:
                reason += f"（请求结果未确认：{outcome}）"
            await wait_to_poll(self.deadline, reason)

    def command(self, action: str, *extra: str) -> str:
        words = ["inkcre-cli", "extension", action, self.coordinate, *extra]
        if self.peer:
            words += ["--peer", self.peer]
        if self.inv.connection_name:
            words += ["--connection", self.inv.connection_name]
        if self.inv.connections_file:
            words += ["--connections-file", str(self.inv.connections_file)]
        return shlex.join(words)

    def source_options(self) -> list[str]:
        if self.registry:
            return ["--registry"]
        if self.source_repository is not None:
            return ["--source-repository", self.source_repository]
        return []

    def select_command(self, distribution: str = "python") -> str:
        return self.command(
            "select",
            "--distribution",
            distribution,
            "--version",
            self.version,
            *self.source_options(),
        )

    def select_then_restore(self, distribution: str = "python") -> str:
        select = self.select_command(distribution)
        if self.was_enabled:
            return f"{select} && {self.command('enable')}"
        return select

    def rerun(self) -> str:
        return self.command("upgrade", "--version", self.version, *self.source_options())

    def next_step(self, row: dict | None, step: str) -> str:
        if row is None or row["distribution"] is None:
            return self.select_then_restore()
        if row["enabled"] and not self.is_target(row):
            return self.rerun()
        if row["restart_required"]:
            if row["enabled"]:
                return "先重启目标 Peer，再运行 " + self.command("status")
            return self.select_then_restore(row["distribution"])
        if self.is_target(row):
            if self.was_enabled and (not row["enabled"] or not row["running"] or row["error"]):
                return self.command("enable")
            return self.command("status")
        if step == "选择" and self.was_enabled:
            return (
                "恢复当前版本的启用状态请运行 "
                + self.command("enable")
                + "。解决选择失败的原因后，再运行 "
                + self.rerun()
            )
        return self.select_then_restore(row["distribution"])

    def after_status(self) -> list[str]:
        lines = [
            "若原操作或重载仍在进行，等结束后重新查询。"
            "若安装失败且需要重启，先修复安装问题并重启目标 Peer。",
        ]
        if self.was_enabled:
            lines += [
                "若仍启用原选择，运行 " + self.rerun(),
                "若原选择已停用且 Peer 已就绪，运行 " + self.select_then_restore(),
                "若目标版本和来源已选中、环境就绪但扩展未运行，运行 " + self.command("enable"),
            ]
        elif self.selection_known:
            lines.append("若 Peer 已就绪且目标版本或来源尚未选中，运行 " + self.select_command())
        else:
            lines += [
                "若已有选择且 Peer 已就绪，运行 " + self.rerun(),
                "若尚未选择且 Peer 已就绪，运行 " + self.select_command(),
            ]
        return lines

    async def report(self, step: str, reason: str) -> str:
        lines = [f"升级 {self.coordinate} 到 {self.version} 在“{step}”步骤停止：{reason}"]
        confirmed = step == "读取当前状态" and self.selection_known
        row = self.row if confirmed else None
        # 诊断也使用本次升级剩余的预算。
        try:
            if step != "读取当前状态":
                row = await self.read(
                    retry=False, deadline=min(self.deadline, time.monotonic() + 2)
                )
                confirmed = True
        except (CommandError, httpx.RequestError, asyncio.CancelledError):
            pass
        query = self.command("status")
        if confirmed:
            lines.append("当前状态：" + (self.describe(row) if row else "尚未选择"))
            if row and self.was_enabled and not row["enabled"]:
                lines.append("扩展已停用但尚未启用。")
        else:
            lines.append("当前状态：未确认")
            if self.row is not None:
                lines.append("最近观测：" + self.describe(self.row))
        if (
            "the Peer remains paused" in reason
            or row
            and row["operation"] == "failed"
            and row["restart_required"]
        ):
            lines.append("下一步：先解决安装或环境应用失败并重启目标 Peer，恢复就绪后运行 " + query)
            lines += self.after_status()
        elif not confirmed or PAUSED in reason or row and row["operation"] in IN_PROGRESS:
            lines.append("下一步：" + query)
            lines += self.after_status()
        else:
            lines.append("下一步：" + self.next_step(row, step))
        return "\n".join(lines)

    @staticmethod
    def describe(row: dict) -> str:
        keys = (
            "version",
            "source_repository",
            "enabled",
            "running",
            "loaded_version",
            "restart_required",
            "operation",
            "error",
        )
        return ", ".join(f"{key}={row.get(key)}" for key in keys)
