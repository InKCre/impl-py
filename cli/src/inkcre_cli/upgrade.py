"""Extension 选择和启停的等待与故障恢复。"""

import asyncio
import shlex
import time
from asyncio import sleep
from dataclasses import dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

import httpx

from .command import Invocation
from .control import DEFAULT_BUDGET, PAUSED, WriteOutcomeUnknown, control
from .errors import CommandError
from .http import AsyncCoreRESTClient

IN_PROGRESS = {"downloading", "applying", "restarting"}
POLL_SECONDS = 2.0
type Action = Literal["disable", "selection", "enable"]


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


class Target(TypedDict):
    """Omitting the repository preserves the current source. Null selects the registry."""

    version: str
    source_repository: NotRequired[str | None]


@dataclass
class Upgrade:
    inv: Invocation
    client: AsyncCoreRESTClient
    path: str
    coordinate: str
    target: Target
    peer: str | None
    deadline: float
    row: dict | None = field(default=None, init=False)
    # None means the initial read failed, so recovery cannot assume a disabled Peer.
    was_enabled: bool | None = field(default=None, init=False)
    target_source: str | None = field(default=None, init=False)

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
        return (
            row["version"] == self.target["version"]
            and row.get("source_repository") == self.target_source
        )

    async def run(self) -> dict:
        step = "读取当前状态"
        try:
            observed = await self.read()
            self.was_enabled = False  # Includes a confirmed missing selection.
            row = self.require_selection(observed)
            self.was_enabled = row["enabled"]
            previous = row["version"]
            self.target_source = self.target.get("source_repository", row.get("source_repository"))
            if self.is_target(row):
                return {"changed": False, "detail": "版本与来源已一致，没有变化", "status": row}

            if self.was_enabled:
                step = "停用"
                await self.wait_for("disable")
            step = "选择"
            await self.wait_for(
                "selection", body={"distribution": row["distribution"], **self.target}
            )
            if self.was_enabled:
                step = "启用"
                await self.wait_for("enable")
        except (CommandError, httpx.RequestError, asyncio.CancelledError) as error:
            interrupted = isinstance(error, asyncio.CancelledError)
            detail = "被中断" if interrupted else str(error)
            raise CommandError(
                await self.report(step, detail),
                status=error.status if isinstance(error, CommandError) else None,
                exit_code=130 if interrupted else 1,
            ) from error
        return {"changed": True, "previous_version": previous, "status": self.row}

    async def wait_for(self, action: Action, *, body: dict | None = None) -> None:
        """响应中断时只查状态，避免重复提交可能已执行的操作。"""
        reason = "未确认目标状态"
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
            if error.reason:
                reason += f"（请求结果未确认：{error.reason}）"
        while not self.completed(action, self.require_selection(await self.read())):
            await wait_to_poll(self.deadline, reason)

    def completed(self, action: Action, row: dict) -> bool:
        if row["operation"] in IN_PROGRESS:
            return False
        if action == "disable":
            return not row["enabled"] and not row["running"]
        if row["error"]:
            raise CommandError(row["error"])
        if row["operation"] or not self.is_target(row):
            return False
        if action == "selection":
            return not row["enabled"] and not row["restart_required"]
        return row["enabled"] and row["running"] and row["loaded_version"] == self.target["version"]

    def command(self, action: str, *extra: str) -> str:
        words = ["inkcre-cli", "extension", action, self.coordinate, *extra]
        if self.peer:
            words += ["--peer", self.peer]
        if self.inv.connection_name:
            words += ["--connection", self.inv.connection_name]
        if self.inv.connections_file:
            words += ["--connections-file", str(self.inv.connections_file)]
        return shlex.join(words)

    def target_options(self) -> list[str]:
        args = ["--version", self.target["version"]]
        if "source_repository" in self.target:
            source = self.target["source_repository"]
            args += ["--registry"] if source is None else ["--source-repository", source]
        return args

    def select_then_restore(self, distribution: str = "python") -> str:
        select = self.command("select", "--distribution", distribution, *self.target_options())
        if self.was_enabled:
            return f"{select} && {self.command('enable')}"
        return select

    def rerun(self) -> str:
        return self.command("upgrade", *self.target_options())

    def next_step(self, row: dict | None, step: str) -> str:
        if row is None or row["distribution"] is None:
            return self.select_then_restore()
        target = self.is_target(row)
        if row["enabled"] and not target:
            return self.rerun()
        if row["restart_required"]:
            if row["enabled"]:
                return "先重启目标 Peer，再运行 " + self.command("status")
            return self.select_then_restore(row["distribution"])
        if target:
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
        elif self.was_enabled is False:
            lines.append(
                "若 Peer 已就绪且目标版本或来源尚未选中，运行 " + self.select_then_restore()
            )
        else:
            lines += [
                "若已有选择且 Peer 已就绪，运行 " + self.rerun(),
                "若尚未选择且 Peer 已就绪，运行 " + self.select_then_restore(),
            ]
        return lines

    async def report(self, step: str, reason: str) -> str:
        lines = [f"升级 {self.coordinate} 到 {self.target['version']} 在“{step}”步骤停止：{reason}"]
        confirmed = step == "读取当前状态" and self.was_enabled is not None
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
        if confirmed:
            lines.append("当前状态：" + (self.describe(row) if row else "尚未选择"))
            if row and self.was_enabled and not row["enabled"]:
                lines.append("扩展已停用但尚未启用。")
        else:
            lines.append("当前状态：未确认")
            if self.row is not None:
                lines.append("最近观测：" + self.describe(self.row))
        query = self.command("status")
        if (
            "the Peer remains paused" in reason
            or row
            and row["operation"] == "failed"
            and row["restart_required"]
        ):
            query = "先解决安装或环境应用失败并重启目标 Peer，恢复就绪后运行 " + query
        elif confirmed and PAUSED not in reason and not (row and row["operation"] in IN_PROGRESS):
            return "\n".join([*lines, "下一步：" + self.next_step(row, step)])
        return "\n".join([*lines, "下一步：" + query, *self.after_status()])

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
