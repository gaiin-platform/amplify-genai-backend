"""
Unit tests for filter/search input handling in shared_inbox.py (#485) and the shared
odata_filters helpers.

The Graph session is mocked; these tests check the request parameters we BUILD. They do
not prove Graph accepts them (that needs a live smoke test).

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import json
import os
import sys
import types
import unittest
from unittest import mock

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)


def _install_stubs():
    """Stub out deployment-only dependencies if they aren't importable locally."""
    try:
        import pycommon.logger  # noqa: F401
    except ImportError:
        logger_mod = types.ModuleType("pycommon.logger")
        logger_mod.getLogger = lambda name: mock.MagicMock()
        sys.modules["pycommon"] = types.ModuleType("pycommon")
        sys.modules["pycommon.logger"] = logger_mod

    if "integrations.oauth" not in sys.modules:
        oauth_mod = types.ModuleType("integrations.oauth")
        oauth_mod.get_ms_graph_session = mock.MagicMock()
        sys.modules["integrations.oauth"] = oauth_mod

    if "integrations.o365.attachment_staging" not in sys.modules:
        staging_mod = types.ModuleType("integrations.o365.attachment_staging")
        staging_mod.stage_attachment_in_s3 = mock.MagicMock()
        staging_mod.staged_attachment_note = mock.MagicMock()
        sys.modules["integrations.o365.attachment_staging"] = staging_mod


_install_stubs()
from integrations.o365 import odata_filters, shared_inbox  # noqa: E402

MAILBOX = "support@example.com"


def graph_response(body=None):
    resp = mock.MagicMock()
    resp.status_code = 200
    resp.ok = True
    resp.json.return_value = body if body is not None else {"value": []}
    resp.text = json.dumps(body or {})
    return resp


class SessionTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = graph_response()
        patcher = mock.patch.object(shared_inbox, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def params(self):
        return self.session.get.call_args.kwargs["params"]


class ListSharedMailboxFilterTests(SessionTestBase):
    def list(self, **kwargs):
        return shared_inbox.list_shared_mailbox_messages("u", MAILBOX, **kwargs)

    def test_offset_without_colon_is_fixed(self):
        self.list(filter_query="receivedDateTime ge 2026-08-16T08:33:00-0500")
        self.assertEqual(self.params["$filter"], "receivedDateTime ge 2026-08-16T08:33:00-05:00")

    def test_missing_timezone_gets_z(self):
        self.list(filter_query="receivedDateTime ge 2026-08-17T08:35:00 and isRead eq false")
        self.assertEqual(
            self.params["$filter"], "receivedDateTime ge 2026-08-17T08:35:00Z and isRead eq false"
        )

    def test_valid_filter_is_unchanged(self):
        raw = "isRead eq false and receivedDateTime ge 2026-09-01T00:00:00Z"
        self.list(filter_query=raw)
        self.assertEqual(self.params["$filter"], raw)

    def test_string_literals_are_not_rewritten(self):
        raw = "subject eq '2026-09-01'"
        self.list(filter_query=raw)
        self.assertEqual(self.params["$filter"], raw)

    def test_invalid_date_raises_shared_inbox_error_before_graph_call(self):
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.list(filter_query="receivedDateTime ge 2026-13-45")
        self.assertIn("Invalid date format", str(ctx.exception))
        self.session.get.assert_not_called()

    def test_no_filter_uses_default_params(self):
        self.list()
        self.assertNotIn("$filter", self.params)
        self.assertEqual(self.params["$orderby"], "receivedDateTime desc")


class SearchSharedMailboxTests(SessionTestBase):
    def search(self, query):
        return shared_inbox.search_shared_mailbox_messages("u", MAILBOX, query)

    def test_plain_text_is_a_quoted_phrase(self):
        self.search("quarterly report")
        self.assertEqual(self.params["$search"], '"quarterly report"')

    def test_embedded_double_quotes_are_escaped(self):
        self.search('the "big" meeting')
        self.assertEqual(self.params["$search"], '"the \\"big\\" meeting"')

    def test_backslash_is_escaped(self):
        self.search("a\\b")
        self.assertEqual(self.params["$search"], '"a\\\\b"')

    def test_outer_quotes_are_not_doubled(self):
        self.search('"quarterly report"')
        self.assertEqual(self.params["$search"], '"quarterly report"')

    def test_query_cannot_break_out_of_the_phrase(self):
        self.search('x" OR subject:secret')
        value = self.params["$search"]
        self.assertEqual(value, '"x\\" OR subject:secret"')


class ODataFilterHelperTests(unittest.TestCase):
    def test_default_error_class_is_value_error(self):
        with self.assertRaises(ValueError):
            odata_filters.normalize_date_boundary("tomorrow", False)

    def test_custom_error_class(self):
        class MyError(Exception):
            pass

        with self.assertRaises(MyError):
            odata_filters.normalize_filter_query_dates("receivedDateTime ge 2026-13-45", MyError)

    def test_escape_odata_string(self):
        self.assertEqual(odata_filters.escape_odata_string("o'brien"), "o''brien")


if __name__ == "__main__":
    unittest.main()
