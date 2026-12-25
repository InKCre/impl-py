import json
import unittest
from unittest.mock import patch

import httpx
from click.testing import CliRunner

from inkcre_cli.command import Invocation
from inkcre_cli.connection import Connection
from inkcre_cli.http import CoreRESTClient
from inkcre_cli.main import cli

NOT_READY = {"detail": "Peer runtime is not ready"}
ABSENT = "inkcre/accounting@0.2.1 is selected but absent from this Peer’s Python environment"
UPGRADE = ["upgrade", "inkcre/accounting", "--version", "0.2.1"]


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakePeer:
    """模拟 Core：select 后先返回 503，再就绪。"""

    def __init__(self, *, enabled=True, version="0.2.0"):
        self.row = {
            "name": "inkcre/accounting",
            "distribution": "python",
            "version": version,
            "source_repository": "https://github.com/InKCre/impl-py",
            "enabled": enabled,
            "running": enabled,
            "loaded_version": version if enabled else None,
            "restart_required": False,
            "operation": None,
            "error": None,
        }
        self.calls = []
        self.bodies = []
        self.unready = 0
        self.failures = {}
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        body = json.loads(request.content) if request.content else None
        action = request.url.path.rsplit("/", 1)[-1]
        if action == "v2":
            action = "status"
        if self.unready:
            self.unready -= 1
            return httpx.Response(503, json=NOT_READY, headers={"Retry-After": "3"})
        if action != "status":
            self.calls.append(action)
            self.bodies.append(body)
        if self.failures.get(action):
            return self.failures[action].pop(0)
        row = self.row
        if action == "disable":
            row.update(enabled=False, running=False)
            self.unready = 1
        elif action == "selection":
            row.update(version=body["version"], loaded_version=None)
            if "source_repository" in body:
                if body["source_repository"] is None:
                    row.pop("source_repository", None)
                else:
                    row["source_repository"] = body["source_repository"]
            self.unready = 2
        elif action == "enable":
            row.update(enabled=True, running=True, loaded_version=row["version"])
        return httpx.Response(200, json={"peer_id": "core", "extensions": [dict(row)]})


class ExtensionUpgradeTests(unittest.TestCase):
    def invoke(self, arguments, handler):
        invocation = Invocation()
        client = CoreRESTClient(
            Connection(base_url="http://core.test", jwt_secret="test-only-secret-at-least-32-bytes")
        )
        client.client.close()
        client.client = httpx.Client(transport=httpx.MockTransport(handler))
        invocation._client = client
        self.clock = clock = Clock()
        try:
            with patch("time.monotonic", clock.monotonic), patch("time.sleep", clock.sleep):
                return CliRunner().invoke(cli, ["--json", "extension", *arguments], obj=invocation)
        finally:
            invocation.close()

    def test_enabled_extension_is_replaced_and_waits_through_reload(self):
        peer = FakePeer()
        result = self.invoke(UPGRADE, peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["disable", "selection", "enable"])
        self.assertEqual(peer.bodies[1], {"distribution": "python", "version": "0.2.1"})
        output = json.loads(result.output)
        self.assertEqual(output["previous_version"], "0.2.0")
        self.assertEqual(output["status"]["loaded_version"], "0.2.1")
        self.assertEqual(self.clock.now, 9)

    def test_upgrade_waits_until_the_target_version_is_running(self):
        peer = FakePeer()
        checks = 0

        def handle(request):
            nonlocal checks
            response = peer(request)
            if peer.calls[-1:] == ["enable"] and request.url.path.endswith("/v2"):
                checks += 1
                if checks == 1:
                    receipt = response.json()
                    receipt["extensions"][0].update(loaded_version="0.2.0")
                    return httpx.Response(200, json=receipt)
            return response

        result = self.invoke(UPGRADE, handle)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(checks, 2)
        self.assertEqual(json.loads(result.output)["status"]["loaded_version"], "0.2.1")

    def test_disabled_extension_is_only_selected(self):
        peer = FakePeer(enabled=False)
        result = self.invoke([*UPGRADE, "--registry"], peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["selection"])
        self.assertIsNone(peer.bodies[0]["source_repository"])

    def test_same_version_and_source_changes_nothing(self):
        peer = FakePeer(version="0.2.1")
        result = self.invoke(UPGRADE, peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, [])
        self.assertFalse(json.loads(result.output)["changed"])

    def test_registry_selection_without_source_field_is_already_current(self):
        peer = FakePeer(version="0.2.1")
        del peer.row["source_repository"]
        result = self.invoke(UPGRADE, peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, [])
        self.assertFalse(json.loads(result.output)["changed"])

    def test_peer_upgrade_reads_and_writes_only_through_the_connected_core(self):
        peer = FakePeer(version="0.2.1")
        result = self.invoke([*UPGRADE, "--peer", "remote", "--registry"], peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["disable", "selection", "enable"])
        self.assertEqual(peer.requests[0].method, "GET")
        self.assertTrue(peer.requests[0].url.path.endswith("/status"))
        self.assertTrue(all(request.url.host == "core.test" for request in peer.requests))
        self.assertTrue(
            all(request.url.params["route_to_peer"] == "remote" for request in peer.requests)
        )

    def test_failure_after_disable_reports_state_and_next_command(self):
        peer = FakePeer()
        peer.failures["selection"] = [httpx.Response(409, json={"detail": "not available"})]
        result = self.invoke(UPGRADE, peer)
        error = result.exception
        self.assertNotEqual(result.exit_code, 0)
        detail = error.detail
        self.assertIn("“选择”步骤停止：not available", detail)
        self.assertIn("已停用但尚未启用", detail)
        self.assertIn(
            "下一步：inkcre-cli extension select inkcre/accounting --distribution python "
            "--version 0.2.1 && inkcre-cli extension enable inkcre/accounting",
            detail,
        )

    def test_enable_waits_for_the_installation_to_appear(self):
        peer = FakePeer(enabled=False, version="0.2.1")

        def handle(request):
            if len(peer.requests) == 0:
                peer.row["enabled"] = True
                peer.row["operation"] = "applying"
                peer.failures["enable"] = [httpx.Response(409, json={"detail": ABSENT})]
            elif len(peer.requests) == 2:
                self.assertTrue(request.url.path.endswith("/v2"))
                peer.row["operation"] = None
            return peer(request)

        result = self.invoke(["enable", "inkcre/accounting"], handle)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["enable", "enable"])
        self.assertEqual(self.clock.now, 2)

    def test_absent_without_installation_fails_without_retrying(self):
        peer = FakePeer()
        peer.failures["enable"] = [httpx.Response(409, json={"detail": ABSENT})]
        result = self.invoke(["enable", "inkcre/accounting"], peer)
        self.assertEqual(result.exception.detail, ABSENT)
        self.assertEqual(peer.calls, ["enable"])

    def test_unknown_outcome_is_checked_before_resubmitting(self):
        peer = FakePeer()

        def handle(request):
            response = peer(request)
            if request.url.path.endswith("/enable"):
                raise httpx.ReadTimeout("timed out", request=request)
            return response

        result = self.invoke(UPGRADE, handle)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["disable", "selection", "enable"])

    def test_control_command_retries_unready_runtime(self):
        peer = FakePeer()
        peer.unready = 3
        result = self.invoke(["disable", "inkcre/accounting"], peer)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(peer.calls, ["disable"])

    def test_control_command_backs_off_without_retry_after(self):
        peer = FakePeer()

        def handle(request):
            if self.clock.now < 3:
                return httpx.Response(503, json=NOT_READY)
            return peer(request)

        result = self.invoke(["disable", "inkcre/accounting"], handle)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.clock.now, 3)
        self.assertEqual(peer.calls, ["disable"])

    def test_reload_that_never_finishes_is_bounded(self):
        peer = FakePeer()
        peer.unready = 10_000
        result = self.invoke(["enable", "inkcre/accounting"], peer)
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("运行时重载未完成", result.exception.detail)
        self.assertEqual(peer.calls, [])

    def test_upgrade_timeout_reports_last_observed_disabled_state(self):
        peer = FakePeer()

        def handle(request):
            response = peer(request)
            if request.url.path.endswith("/disable"):
                peer.unready = 3
            return response

        result = self.invoke([*UPGRADE, "--timeout-seconds", "3"], handle)
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("在“停用”步骤停止", result.exception.detail)
        self.assertIn("当前状态：未确认", result.exception.detail)
        self.assertIn("enabled=False", result.exception.detail)
        self.assertIn(
            "下一步：inkcre-cli extension status inkcre/accounting", result.exception.detail
        )
        self.assertEqual(peer.calls, ["disable"])
        self.assertLessEqual(self.clock.now, 3)


if __name__ == "__main__":
    unittest.main()
