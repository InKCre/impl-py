import json
import unittest

from cli_harness import exchange


class OrganizationCommandTests(unittest.TestCase):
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
                request, output = exchange(
                    ["organization", *options], {"id": 42, "status": "pending"}, status=201
                )
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.url.path, "/jobs")
                self.assertEqual(json.loads(request.content), expected)
                self.assertEqual(output["id"], 42)


if __name__ == "__main__":
    unittest.main()
