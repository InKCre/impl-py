import json
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from inkcre_cli.command import Invocation
from inkcre_cli.main import cli


class RecallTests(unittest.TestCase):
    def test_continue_one_ranking(self):
        for mode in ["lexical", "semantic"]:
            with (
                self.subTest(mode=mode),
                patch.object(Invocation, "client"),
                patch.object(
                    Invocation, "send", return_value={"matches": [], "next_cursor": "next"}
                ) as send,
            ):
                result = CliRunner().invoke(
                    cli,
                    [
                        "--json",
                        "recall",
                        "needle",
                        "--mode",
                        mode,
                        "--cursor",
                        "page",
                        "--limit",
                        "57",
                    ],
                    obj=Invocation(),
                )
                self.assertEqual(result.exit_code, 0, result.output)
                body = send.call_args.kwargs["body"]
                self.assertEqual(body["cursor"], "page")
                self.assertEqual(body.get("options", body)["limit"], 57)
                self.assertEqual(json.loads(result.output)[0]["next_cursor"], "next")

    def test_cursor_never_reused_across_modes(self):
        result = CliRunner().invoke(
            cli,
            ["recall", "needle", "--mode", "lexical", "--mode", "semantic", "--cursor", "page"],
            obj=Invocation(),
        )
        self.assertIn("使用 --cursor", result.output)
