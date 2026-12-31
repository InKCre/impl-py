import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from cli_harness import invoke


class UploadTests(unittest.TestCase):
    def test_upload_continues_after_a_missing_file(self):
        seen = []

        def handle(request):
            self.assertEqual(request.url.path, "/files")
            self.assertTrue(request.headers["authorization"].startswith("Bearer "))
            filename = request.url.params["filename"]
            seen.append((filename, request.read()))
            return httpx.Response(200, json={"id": len(seen), "filename": filename})

        with TemporaryDirectory() as temp:
            directory = Path(temp)
            first = directory / "示例.csv"
            last = directory / "after.csv"
            first.write_bytes(b"sample")
            last.write_bytes(b"after")
            result = invoke(["upload", str(first), str(directory / "missing"), str(last)], handle)

        self.assertNotEqual(result.exit_code, 0)
        rows = json.loads(result.output)
        self.assertEqual(rows[0]["id"], 1)
        self.assertIn("error", rows[1])
        self.assertEqual(rows[2]["id"], 2)
        self.assertEqual(seen, [("示例.csv", b"sample"), ("after.csv", b"after")])
