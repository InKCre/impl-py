import json
import unittest

from cli_harness import exchange


class ExtensionSelectionTests(unittest.TestCase):
    def test_select_uses_v2_body_and_optional_target_peer(self):
        for distribution, options, params in (
            ("python", [], {}),
            ("module_federation", ["--peer", "web-peer"], {"route_to_peer": "web-peer"}),
        ):
            with self.subTest(distribution=distribution):
                arguments = [
                    "select",
                    "inkcre/rss",
                    "--distribution",
                    distribution,
                    "--version",
                    "1.2.3",
                ]
                request, output = exchange(
                    ["extension", *arguments, *options],
                    {"distribution": distribution, "enabled": False},
                )
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.url.path, "/extensions/inkcre/rss/selection")
                self.assertEqual(dict(request.url.params), params)
                self.assertEqual(
                    json.loads(request.content), {"distribution": distribution, "version": "1.2.3"}
                )
                self.assertIs(output["enabled"], False)

    def test_select_preserves_explicit_repository_and_registry_sources(self):
        repository = "https://github.com/InKCre/impl-py"
        arguments = ["select", "inkcre/rss", "--distribution", "python", "--version", "1.2.3"]
        for options, expected in (
            (["--source-repository", repository], repository),
            (["--registry"], None),
        ):
            with self.subTest(options=options):
                request, _ = exchange(["extension", *arguments, *options], {})
                self.assertEqual(
                    json.loads(request.content),
                    {"distribution": "python", "version": "1.2.3", "source_repository": expected},
                )

    def test_unselect_preserves_status_receipt(self):
        receipt = {"peer_id": "web-peer", "extensions": [{"distribution": None, "enabled": False}]}

        request, output = exchange(
            ["extension", "unselect", "inkcre/rss", "--peer", "web-peer"], receipt
        )
        self.assertEqual(request.method, "DELETE")
        self.assertEqual(request.url.path, "/extensions/inkcre/rss/selection")
        self.assertEqual(dict(request.url.params), {"route_to_peer": "web-peer"})
        self.assertEqual(output, receipt)

    def test_config_schema_comes_from_current_peer_not_shared_identity(self):
        schema = {"type": "object", "properties": {"token": {"type": "string"}}}
        status = {
            "peer_id": "core-peer",
            "extensions": [{"name": "inkcre/rss", "config_schema": schema}],
        }

        for args, expected in (
            (["config", "replace", "inkcre/rss", "--schema"], schema),
            (["status", "inkcre/rss"], status),
        ):
            with self.subTest(args=args):
                request, output = exchange(["extension", *args], status)
                self.assertEqual(request.method, "POST")
                self.assertEqual(request.url.path, "/extension-management/v2")
                self.assertEqual(
                    json.loads(request.content), {"action": "status", "extension": "inkcre/rss"}
                )
                self.assertEqual(output, expected)


if __name__ == "__main__":
    unittest.main()
