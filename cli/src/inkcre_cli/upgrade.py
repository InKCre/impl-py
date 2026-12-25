"""Extension 选择和启停的等待与故障恢复。"""

import shlex
import time
from collections.abc import Callable
from typing import Any

import httpx

from .command import Invocation
from .control import DEFAULT_BUDGET, control
from .errors import CommandError

IN_PROGRESS = {"downloading", "applying", "restarting"}
POLL_SECONDS = 2.0


def status(
    inv: Invocation,
    path: str,
    coordinate: str | None,
    peer: str | None = None,
    *,
    deadline: float | None = None,
    retry: bool = True,
) -> dict:
    if peer is not None:
        return control(
            inv,
            "GET",
            path + "/status",
            params={"route_to_peer": peer},
            deadline=deadline,
            retry=retry,
        )
    return control(
        inv,
        "POST",
        "/extension-management/v2",
        body={"action": "status", "extension": coordinate},
        read_only=True,
        deadline=deadline,
        retry=retry,
    )


def status_row(result: dict, coordinate: str) -> dict | None:
    return next((row for row in result["extensions"] if row["name"] == coordinate), None)


def wait_to_poll(deadline: float, reason: str) -> None:
    if time.monotonic() + POLL_SECONDS >= deadline:
        raise CommandError(f"等待超时，{reason}")
    time.sleep(POLL_SECONDS)


def enable(
    inv: Invocation, path: str, coordinate: str, peer: str | None, *, deadline: float | None = None
) -> Any:
    if deadline is None:
        deadline = time.monotonic() + DEFAULT_BUDGET
    while True:
        try:
            return control(
                inv,
                "POST",
                path + "/enable",
                params={"route_to_peer": peer},
                deadline=deadline,
            )
        except CommandError as error:
            if error.status != 409 or "is selected but absent from this Peer" not in str(error):
                raise
            result = status(inv, path, coordinate, peer, deadline=deadline)
            row = status_row(result, coordinate)
            if not row or row["operation"] not in IN_PROGRESS:
                raise
            while row and row["operation"] in IN_PROGRESS:
                wait_to_poll(deadline, "扩展安装尚未完成")
                result = status(inv, path, coordinate, peer, deadline=deadline)
                row = status_row(result, coordinate)
            if not row or row["operation"] == "failed":
                raise CommandError((row or {}).get("error") or error.detail) from error
            if row["running"] and row["loaded_version"] == row["version"] and not row["error"]:
                return result


class Upgrade:
    def __init__(
        self,
        inv: Invocation,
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

    def read(self, *, retry: bool = True, deadline: float | None = None) -> dict:
        result = status(
            self.inv,
            self.path,
            self.coordinate,
            self.peer,
            deadline=self.deadline if deadline is None else deadline,
            retry=retry,
        )
        self.row = row = status_row(result, self.coordinate)
        if row is None or row["distribution"] is None:
            raise CommandError(f"目标 Peer 尚未选择 {self.coordinate}，请先运行 extension select")
        return row

    def is_target(self, row: dict) -> bool:
        return row["version"] == self.version and row.get("source_repository") == self.target_source

    def run(self) -> dict:
        step = "读取当前状态"
        try:
            row = self.read()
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
                self.wait_for(
                    "disable",
                    lambda row: not row["enabled"] and not row["running"],
                    check_error=False,
                )
            step = "选择"
            self.wait_for(
                "selection",
                lambda row: (
                    self.is_target(row) and not row["enabled"] and not row["restart_required"]
                ),
                body=body,
            )
            if self.was_enabled:
                step = "启用"
                self.wait_for(
                    "enable",
                    lambda row: (
                        self.is_target(row)
                        and row["enabled"]
                        and row["running"]
                        and row["loaded_version"] == self.version
                    ),
                )
        except (CommandError, httpx.RequestError, KeyboardInterrupt) as error:
            detail = "被中断" if isinstance(error, KeyboardInterrupt) else str(error)
            raise CommandError(
                self.report(step, detail),
                status=error.status if isinstance(error, CommandError) else None,
                exit_code=130 if isinstance(error, KeyboardInterrupt) else 1,
            ) from error
        return {"changed": True, "previous_version": previous, "status": self.row}

    def change(self, action: str, *, body: dict | None = None) -> str | None:
        """响应中断时只查状态，避免重复提交可能已执行的操作。"""
        try:
            if action == "enable":
                result = enable(
                    self.inv, self.path, self.coordinate, self.peer, deadline=self.deadline
                )
            else:
                result = control(
                    self.inv,
                    "POST",
                    self.path + "/" + action,
                    params={"route_to_peer": self.peer},
                    body=body,
                    deadline=self.deadline,
                    timeout=None,
                )
            self.row = status_row(result, self.coordinate)
        except CommandError as error:
            if error.status not in {502, 504} or isinstance(error.__cause__, CommandError):
                raise
            return str(error)
        except (
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.WriteError,
            httpx.WriteTimeout,
            httpx.RemoteProtocolError,
        ) as error:
            return str(error)
        return None

    def wait_for(
        self,
        action: str,
        done: Callable[[dict], bool],
        *,
        body: dict | None = None,
        check_error: bool = True,
    ) -> None:
        outcome = self.change(action, body=body)
        while True:
            row = self.read()
            if row["operation"] not in IN_PROGRESS:
                if check_error and row["error"]:
                    raise CommandError(row["error"])
                if (not check_error or not row["operation"]) and done(row):
                    return
            reason = "未确认目标状态"
            if outcome:
                reason += f"（请求结果未确认：{outcome}）"
            wait_to_poll(self.deadline, reason)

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

    def next_step(self, row: dict) -> str:
        rerun = self.command("upgrade", "--version", self.version, *self.source_options())
        if not self.was_enabled or (row["enabled"] and not self.is_target(row)):
            return rerun
        if self.is_target(row):
            return self.command("status" if row["running"] else "enable")
        select = self.command(
            "select",
            "--distribution",
            row["distribution"],
            "--version",
            self.version,
            *self.source_options(),
        )
        return f"{select} && {self.command('enable')}"

    def report(self, step: str, reason: str) -> str:
        lines = [f"升级 {self.coordinate} 到 {self.version} 在“{step}”步骤停止：{reason}"]
        row = None
        # 诊断也使用本次升级剩余的预算。
        try:
            if step != "读取当前状态":
                row = self.read(retry=False, deadline=min(self.deadline, time.monotonic() + 2))
        except (CommandError, httpx.RequestError, KeyboardInterrupt):
            pass
        if row is None:
            lines.append("当前状态：未确认")
            if self.row is not None:
                lines.append("最近观测：" + self.describe(self.row))
            lines.append("下一步：" + self.command("status"))
            if self.was_enabled:
                lines.append("若目标版本已选中但尚未启用，运行 " + self.command("enable"))
                if self.row and not self.row["enabled"] and not self.is_target(self.row):
                    lines.append("若仍是停用的原版本，运行 " + self.next_step(self.row))
        else:
            lines.append("当前状态：" + self.describe(row))
            if self.was_enabled and not row["enabled"]:
                lines.append("扩展已停用但尚未启用。")
            lines.append("下一步：" + self.next_step(row))
        return "\n".join(lines)

    @staticmethod
    def describe(row: dict) -> str:
        keys = (
            "version",
            "source_repository",
            "enabled",
            "running",
            "loaded_version",
            "operation",
            "error",
        )
        return ", ".join(f"{key}={row.get(key)}" for key in keys)
