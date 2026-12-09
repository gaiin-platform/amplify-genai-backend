import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock

MODULE_PATH = Path(__file__).parents[1] / "service" / "documentation_url.py"
spec = importlib.util.spec_from_file_location("documentation_url", MODULE_PATH)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class DocumentationUrlTests(unittest.TestCase):
    def test_saves_trimmed_https_urls_and_allows_clearing(self):
        cases = [
            ("", ""),
            (" \t\n ", ""),
            (
                " https://docs.example.test/guide?q=a%20b#help ",
                "https://docs.example.test/guide?q=a%20b#help",
            ),
            ("HTTPS://docs.example.test:8443/", "HTTPS://docs.example.test:8443/"),
            ("https://[2001:db8::1]:8443/", "https://[2001:db8::1]:8443/"),
            ("https://ドキュメント.example.test/", "https://ドキュメント.example.test/"),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                persist = Mock(return_value={"success": True})
                self.assertEqual(module.update_documentation_url(value, persist), {"success": True})
                persist.assert_called_once_with(expected)

    def test_rejects_invalid_values_before_persistence(self):
        for value in (
            None,
            123,
            "/guide",
            "//docs.example.test",
            "http://docs.example.test",
            "data:text/plain,example",
            "https:docs.example.test",
            "https:///docs.example.test",
            "https://user:password@docs.example.test",
            "https://@docs.example.test",
            "https://user%40docs.example.test",
            "https://docs.example.test:65536",
            "https://docs.example.test:",
            "https://[2001:db8:::1]",
            "https://docs.example.test\\guide",
            "https://docs.example.test/with spaces",
            "https://docs.example.test/guide\x01",
        ):
            with self.subTest(value=value):
                persist = Mock()
                self.assertEqual(
                    module.update_documentation_url(value, persist),
                    {"success": False, "message": module.DOCUMENTATION_URL_ERROR},
                )
                persist.assert_not_called()

    def test_returns_the_persistence_result(self):
        error = {"success": False, "message": "Write failed"}
        persist = Mock(return_value=error)
        self.assertEqual(module.update_documentation_url("https://docs.example.test/", persist), error)
