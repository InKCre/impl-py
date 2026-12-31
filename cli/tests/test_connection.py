import json
import tempfile
import unittest
from pathlib import Path

from click.testing import CliRunner
from pydantic import ValidationError

from inkcre_cli.main import cli


class ConnectionTests(unittest.TestCase):
    def test_broken_entry_does_not_block_use_replacement_or_removal(self):
        runner = CliRunner()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "connections.json"
            good = {"base_url": "https://example.org/", "jwt_secret": "test-only"}
            broken = {"jwt_secret": "other-secret"}
            entries = {"good": good, "old": broken, "bad": None}
            path.write_text(json.dumps({"default": "bad", "connections": entries}))

            def run(*args):
                return runner.invoke(
                    cli, ["--json", "--connections-file", str(path), "connection", *args]
                )

            listed = run("list")
            self.assertEqual(listed.exit_code, 0, listed.exception)
            self.assertNotIn("secret", listed.output)
            self.assertEqual(json.loads(listed.output)["connections"]["old"], {"base_url": None})
            self.assertEqual(json.loads(run("get", "good").output), good)
            self.assertIsInstance(run("use", "old").exception, ValidationError)
            self.assertEqual(run("delete", "bad").exit_code, 0)
            saved = json.loads(path.read_text())
            self.assertIsNone(saved["default"])
            self.assertEqual(saved["connections"]["old"], broken)
            self.assertEqual(run("set", "old", "--input-json", json.dumps(good)).exit_code, 0)
            self.assertEqual(json.loads(run("get", "old").output), good)
