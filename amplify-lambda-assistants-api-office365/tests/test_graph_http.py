"""
Unit tests for integrations.graph_http.GraphSession (default Graph request timeout).

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import ast
import os
import sys
import unittest
from unittest import mock

import requests

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)

from integrations import graph_http  # noqa: E402
from integrations.graph_http import GraphSession  # noqa: E402

ENV_KEYS = ("GRAPH_CONNECT_TIMEOUT_SECONDS", "GRAPH_READ_TIMEOUT_SECONDS")


class GraphSessionTimeoutTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ENV_KEYS:
            os.environ.pop(key, None)

    def _send(self, method, *args, **kwargs):
        session = GraphSession()
        with mock.patch.object(requests.Session, "send") as send:
            send.return_value = mock.MagicMock()
            getattr(session, method)(*args, **kwargs)
        return send.call_args.kwargs

    def test_every_verb_gets_default_timeout(self):
        for method in ("get", "post", "patch", "put", "delete"):
            sent = self._send(method, "https://graph.microsoft.com/v1.0/me")
            self.assertEqual(sent["timeout"], (5, 15), method)

    def test_explicit_timeout_is_respected(self):
        sent = self._send("get", "https://graph.microsoft.com/v1.0/me", timeout=60)
        self.assertEqual(sent["timeout"], 60)

    def test_env_overrides(self):
        os.environ["GRAPH_CONNECT_TIMEOUT_SECONDS"] = "2"
        os.environ["GRAPH_READ_TIMEOUT_SECONDS"] = "9.5"
        sent = self._send("get", "https://graph.microsoft.com/v1.0/me")
        self.assertEqual(sent["timeout"], (2.0, 9.5))

    def test_invalid_env_values_fall_back_to_defaults(self):
        for bad in ("abc", "0", "-3", ""):
            os.environ["GRAPH_CONNECT_TIMEOUT_SECONDS"] = bad
            os.environ["GRAPH_READ_TIMEOUT_SECONDS"] = bad
            self.assertEqual(graph_http.default_timeout(), (5, 15), repr(bad))

    def test_timeout_surfaces_as_request_exception(self):
        session = GraphSession()
        with mock.patch.object(
            requests.Session, "send", side_effect=requests.exceptions.ReadTimeout("slow")
        ):
            with self.assertRaises(requests.RequestException):
                session.get("https://graph.microsoft.com/v1.0/me")


class OauthUsesGraphSessionTest(unittest.TestCase):
    def test_get_ms_graph_session_builds_a_graph_session(self):
        path = os.path.join(SERVICE_ROOT, "integrations", "oauth.py")
        with open(path) as f:
            tree = ast.parse(f.read())
        func = next(
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.FunctionDef) and n.name == "get_ms_graph_session"
        )
        called = {
            n.func.id
            for n in ast.walk(func)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        self.assertIn("GraphSession", called)
        plain = [
            n
            for n in ast.walk(func)
            if isinstance(n, ast.Attribute) and n.attr == "Session"
        ]
        self.assertEqual(plain, [], "get_ms_graph_session must not build a plain requests.Session")


if __name__ == "__main__":
    unittest.main()
