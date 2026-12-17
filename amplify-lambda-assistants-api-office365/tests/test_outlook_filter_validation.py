"""
Unit tests for date normalization and string escaping in Outlook list/search (#379).

The Graph session is mocked; these tests check the $filter we BUILD. They do not prove
Graph accepts it (that needs a live smoke test).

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

    if "integrations.o365.admin_config" not in sys.modules:
        admin_mod = types.ModuleType("integrations.o365.admin_config")
        admin_mod.get_default_timezone_windows = lambda: "UTC"
        sys.modules["integrations.o365.admin_config"] = admin_mod

    if "integrations.o365.attachment_staging" not in sys.modules:
        staging_mod = types.ModuleType("integrations.o365.attachment_staging")
        staging_mod.stage_attachment_in_s3 = mock.MagicMock()
        staging_mod.staged_attachment_note = mock.MagicMock()
        sys.modules["integrations.o365.attachment_staging"] = staging_mod


_install_stubs()
from integrations.o365 import outlook  # noqa: E402


def graph_response(status=200, body=None):
    resp = mock.MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    resp.json.return_value = body if body is not None else {"value": []}
    resp.text = json.dumps(body or {})
    return resp


class NormalizeDateBoundaryTests(unittest.TestCase):
    def norm(self, value, is_end=False):
        return outlook._normalize_date_boundary(value, is_end)

    def test_offset_without_colon_gets_colon(self):
        # the exact value from the production errors in #379
        self.assertEqual(self.norm("2026-08-16T08:33:00-0500"), "2026-08-16T08:33:00-05:00")
        self.assertEqual(self.norm("2026-08-16T08:33:00+0530"), "2026-08-16T08:33:00+05:30")

    def test_hour_only_offset(self):
        self.assertEqual(self.norm("2026-08-16T08:33:00-05"), "2026-08-16T08:33:00-05:00")

    def test_missing_timezone_gets_z(self):
        self.assertEqual(self.norm("2026-08-17T08:35:00"), "2026-08-17T08:35:00Z")

    def test_missing_seconds_are_filled(self):
        self.assertEqual(self.norm("2026-08-17T08:35"), "2026-08-17T08:35:00Z")

    def test_space_separator_and_lowercase_z(self):
        self.assertEqual(self.norm("2026-08-17 08:35:00z"), "2026-08-17T08:35:00Z")

    def test_valid_values_are_unchanged(self):
        for value in (
            "2026-08-16T13:33:00Z",
            "2026-08-16T08:33:00-05:00",
            "2026-08-16T08:33:00.123Z",
            "2026-08-16T08:33:00.123+02:00",
        ):
            self.assertEqual(self.norm(value), value)

    def test_date_only_uses_start_or_end_of_day(self):
        self.assertEqual(self.norm("2026-08-16"), "2026-08-16T00:00:00Z")
        self.assertEqual(self.norm("2026-08-16", is_end=True), "2026-08-16T23:59:59Z")

    def test_invalid_values_raise(self):
        for value in ("tomorrow", "2026-02-30", "2026-08-16T25:00:00Z", "08/16/2026"):
            with self.assertRaises(outlook.OutlookError, msg=value) as ctx:
                self.norm(value)
            self.assertIn("Invalid date format", str(ctx.exception))


class NormalizeFilterQueryTests(unittest.TestCase):
    def norm(self, query):
        return outlook._normalize_filter_query_dates(query)

    def test_production_failure_values_are_fixed(self):
        self.assertEqual(
            self.norm("receivedDateTime ge 2026-08-16T08:33:00-0500"),
            "receivedDateTime ge 2026-08-16T08:33:00-05:00",
        )
        self.assertEqual(
            self.norm("receivedDateTime ge 2026-08-17T08:35:00"),
            "receivedDateTime ge 2026-08-17T08:35:00Z",
        )

    def test_range_with_multiple_dates(self):
        self.assertEqual(
            self.norm(
                "receivedDateTime ge 2026-08-16T08:33:00-0500 and receivedDateTime le 2026-08-17T08:35:00"
            ),
            "receivedDateTime ge 2026-08-16T08:33:00-05:00 and receivedDateTime le 2026-08-17T08:35:00Z",
        )

    def test_quoted_date_is_unquoted(self):
        self.assertEqual(
            self.norm("receivedDateTime ge '2026-08-16T13:33:00Z'"),
            "receivedDateTime ge 2026-08-16T13:33:00Z",
        )

    def test_date_only_edges_follow_the_operator(self):
        self.assertEqual(self.norm("receivedDateTime ge 2026-08-16"), "receivedDateTime ge 2026-08-16T00:00:00Z")
        self.assertEqual(self.norm("receivedDateTime lt 2026-08-16"), "receivedDateTime lt 2026-08-16T00:00:00Z")
        self.assertEqual(self.norm("receivedDateTime le 2026-08-16"), "receivedDateTime le 2026-08-16T23:59:59Z")
        self.assertEqual(self.norm("receivedDateTime gt 2026-08-16"), "receivedDateTime gt 2026-08-16T23:59:59Z")

    def test_parenthesized_comparison(self):
        self.assertEqual(
            self.norm("(receivedDateTime ge 2026-08-16T08:33:00-0500)"),
            "(receivedDateTime ge 2026-08-16T08:33:00-05:00)",
        )

    def test_valid_filter_is_unchanged(self):
        raw = "inferenceClassification eq 'focused' and receivedDateTime ge 2026-09-01T00:00:00Z"
        self.assertEqual(self.norm(raw), raw)

    def test_text_in_string_literals_is_not_rewritten(self):
        for raw in (
            "subject eq '2026-09-01'",
            "contains(subject, 'Report ge 2026-09-01')",
            "contains(subject, '2026-09-01T08:30')",
        ):
            self.assertEqual(self.norm(raw), raw)

    def test_invalid_calendar_date_raises(self):
        with self.assertRaises(outlook.OutlookError):
            self.norm("receivedDateTime ge 2026-13-45")


class SessionTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = graph_response()
        patcher = mock.patch.object(outlook, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def sent_filter(self):
        return self.session.get.call_args.kwargs["params"].get("$filter")


class ListMessagesFilterQueryTests(SessionTestBase):
    def test_filter_query_dates_are_normalized(self):
        outlook.list_messages("u", filter_query="receivedDateTime ge 2026-08-16T08:33:00-0500")
        self.assertEqual(self.sent_filter, "receivedDateTime ge 2026-08-16T08:33:00-05:00")

    def test_normalized_before_combining_with_date_params(self):
        outlook.list_messages(
            "u",
            filter_query="receivedDateTime ge 2026-08-16T08:33:00-0500 or isRead eq false",
            focused_only=True,
        )
        self.assertEqual(
            self.sent_filter,
            "(receivedDateTime ge 2026-08-16T08:33:00-05:00 or isRead eq false) "
            "and inferenceClassification eq 'focused'",
        )

    def test_invalid_date_in_filter_query_fails_before_graph_call(self):
        with self.assertRaises(outlook.OutlookError):
            outlook.list_messages("u", filter_query="receivedDateTime ge 2026-13-45")
        self.session.get.assert_not_called()


class SearchMessagesKqlTests(SessionTestBase):
    def search(self, query):
        return outlook.search_messages("u", query)

    def test_received_range_is_normalized(self):
        self.search("received:>=2026-08-16T08:33:00-0500 received:<=2026-08-17T08:35:00")
        self.assertEqual(
            self.sent_filter,
            "receivedDateTime ge 2026-08-16T08:33:00-05:00 and receivedDateTime le 2026-08-17T08:35:00Z",
        )

    def test_received_date_only_edges(self):
        self.search("received:>=2026-08-16 received:<=2026-08-20")
        self.assertEqual(
            self.sent_filter,
            "receivedDateTime ge 2026-08-16T00:00:00Z and receivedDateTime le 2026-08-20T23:59:59Z",
        )

    def test_received_without_operator_is_ge_start_of_day(self):
        self.search("received:2026-08-16")
        self.assertEqual(self.sent_filter, "receivedDateTime ge 2026-08-16T00:00:00Z")

    def test_invalid_received_value_fails_before_graph_call(self):
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.search("received:>=yesterday")
        self.assertIn("Invalid date format", str(ctx.exception))
        self.session.get.assert_not_called()

    def test_single_quotes_are_escaped(self):
        self.search("from:o'brien@example.com subject:d'accord")
        self.assertEqual(
            self.sent_filter,
            "from/emailAddress/address eq 'o''brien@example.com' and contains(subject, 'd''accord')",
        )

    def test_to_is_escaped(self):
        self.search("to:o'neil@example.com")
        self.assertEqual(
            self.sent_filter,
            "toRecipients/any(r: r/emailAddress/address eq 'o''neil@example.com')",
        )

    def test_plain_values_are_unchanged(self):
        self.search("from:alice@example.com subject:budget")
        self.assertEqual(
            self.sent_filter,
            "from/emailAddress/address eq 'alice@example.com' and contains(subject, 'budget')",
        )


if __name__ == "__main__":
    unittest.main()
