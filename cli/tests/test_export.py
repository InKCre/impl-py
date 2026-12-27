import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from cli_harness import invoke

from inkcre_cli.errors import CommandError


class ExportTests(unittest.TestCase):
    def test_attachment_can_fill_only_the_mapped_null(self):
        def download(value):
            body = (
                b"--part\r\nContent-Type: application/json\r\n\r\n"
                b'{"value":[{"a/b":' + value + b'}],"parts":{"/0/a~1b":"x"}}\r\n'
                b"--part\r\nContent-ID: <x>\r\n\r\n\x00\xff\r\n--part--\r\n"
            )
            return invoke(
                ["get", "block:2", "--output-dir", directory],
                lambda _: httpx.Response(
                    200, content=body, headers={"Content-Type": "multipart/related; boundary=part"}
                ),
            )

        with TemporaryDirectory() as directory:
            self.assertIsInstance(download(b'"kept"').exception, CommandError)
            self.assertFalse(list(Path(directory).iterdir()))
            entry = Path(json.loads(download(b"null").output)["file"])
            attachment = json.loads(entry.read_text())[0]["a/b"]["file"]
            self.assertEqual((entry.parent / attachment).read_bytes(), b"\x00\xff")
