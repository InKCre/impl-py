import json
import unittest

import httpx
from click.testing import CliRunner

from inkcre_cli.command import Invocation
from inkcre_cli.connection import Connection
from inkcre_cli.http import CoreRESTClient
from inkcre_cli.main import cli


class OrganizationCommandTests(unittest.TestCase):
    def invoke(self, arguments, handler):
        invocation = Invocation()
        client = CoreRESTClient(
            Connection(base_url="http://core.test", jwt_secret="test-only-secret-at-least-32-bytes")
        )
        client.client.close()
        client.client = httpx.Client(transport=httpx.MockTransport(handler))
        invocation._client = client
        try:
            return CliRunner().invoke(cli, ["--json", "organization", *arguments], obj=invocation)
        finally:
            invocation.close()

    def test_interpret_dispatches_explicit_media_interpretation_job(self):
        for options, expected in (
            (
                ["interpret", "18355"],
                {
                    "type": "core.organization.media_interpretation.explicit.v1",
                    "parameters": {"block": 18355, "recompute": False},
                    "timeout_seconds": None,
                },
            ),
            (
                ["interpret", "18238", "--recompute", "--timeout-seconds", "900"],
                {
                    "type": "core.organization.media_interpretation.explicit.v1",
                    "parameters": {"block": 18238, "recompute": True},
                    "timeout_seconds": 900,
                },
            ),
        ):
            with self.subTest(options=options):
                requests = []

                def handle(request, requests=requests):
                    requests.append(request)
                    return httpx.Response(201, json={"id": 42, "status": "pending"})

                result = self.invoke(options, handle)
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertEqual(len(requests), 1)
                self.assertEqual(requests[0].method, "POST")
                self.assertEqual(requests[0].url.path, "/jobs")
                self.assertEqual(json.loads(requests[0].content), expected)
                self.assertEqual(json.loads(result.output)["id"], 42)


if __name__ == "__main__":
    unittest.main()
