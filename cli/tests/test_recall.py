import json
import unittest
from pathlib import Path

import httpx
from cli_harness import exchange, invoke


class RecallTests(unittest.TestCase):
    def test_continue_one_ranking(self):
        paths = json.loads((Path(__file__).parents[2] / "contracts/http/openapi.json").read_text())[
            "paths"
        ]
        page = {"status": "found", "items": [{"entity": "block:27"}], "next_cursor": "next"}
        for mode in ("lexical", "semantic"):
            request, result = exchange(
                ["recall", "needle", "--mode", mode, "--cursor", "page", "--limit", "57"], page
            )
            self.assertIn(request.method.lower(), paths[request.url.path])
            self.assertEqual(
                json.loads(request.content),
                {"query": "needle", "features": [mode], "cursor": "page", "limit": 57},
            )
            self.assertEqual(result, [{"mode": mode, **page}])

    def test_rankings_keep_separate_options_cursors_and_failures(self):
        args = ["recall", "needle", "--mode", "lexical", "--mode", "semantic", "--profile", "7"]
        self.assertEqual(invoke([*args, "--cursor", "page"], self.fail).exit_code, 2)
        sent = []
        error = {"feature": "semantic", "code": "budget", "message": "no budget"}

        def reply(request):
            sent.append(json.loads(request.content))
            if len(sent) == 1:
                return httpx.Response(200, json={"status": "not_found", "items": []})
            return httpx.Response(200, json={"status": "failed", "items": [], "errors": [error]})

        result = invoke(args, reply)
        self.assertEqual(
            sent,
            [
                {"query": "needle", "features": ["lexical"]},
                {"query": "needle", "features": ["semantic"], "profile": 7},
            ],
        )
        self.assertEqual(result.exit_code, 1)
        first, second = json.loads(result.stdout)
        self.assertEqual(first["status"], "not_found")
        self.assertEqual(second["error"]["detail"], [error])
