"""
Unit tests for integrations.o365.outlook.update_draft.

These tests mock the Microsoft Graph session, so they verify the requests we BUILD
and how we handle responses. They do not prove Graph accepts the PATCH payloads;
that still needs a live smoke test.

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import ast
import json
import os
import sys
import types
import unittest
from unittest import mock

import requests

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)

CORE_PATH = os.path.join(SERVICE_ROOT, "service", "core.py")


def _install_stubs():
    """Stub out deployment-only dependencies if they aren't importable locally."""
    try:
        import pycommon.logger  # noqa: F401
    except ImportError:
        logger_mod = types.ModuleType("pycommon.logger")
        logger_mod.getLogger = lambda name: mock.MagicMock()
        sys.modules["pycommon"] = types.ModuleType("pycommon")
        sys.modules["pycommon.logger"] = logger_mod

    # oauth and admin_config pull in boto3/AWS; outlook only needs two names from them.
    oauth_mod = types.ModuleType("integrations.oauth")
    oauth_mod.get_ms_graph_session = mock.MagicMock()
    sys.modules["integrations.oauth"] = oauth_mod

    admin_mod = types.ModuleType("integrations.o365.admin_config")
    admin_mod.get_default_timezone_windows = lambda: "UTC"
    sys.modules["integrations.o365.admin_config"] = admin_mod


_install_stubs()
from integrations.o365 import outlook  # noqa: E402

GRAPH = outlook.GRAPH_ENDPOINT


def graph_response(status=200, body=None):
    resp = mock.MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    resp.json.return_value = body if body is not None else {"value": []}
    resp.text = json.dumps(body or {})
    return resp


def graph_error(status, code, message):
    return graph_response(status, {"error": {"code": code, "message": message}})


def addr(address):
    return {"emailAddress": {"address": address}}


class UpdateDraftTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = graph_response(
            200, {"id": "D1", "isDraft": True, "subject": "Old subject"}
        )
        self.session.patch.return_value = graph_response(
            200, {"id": "D1", "isDraft": True, "subject": "Old subject"}
        )
        patcher = mock.patch.object(outlook, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, draft_id="D1", **kwargs):
        return outlook.update_draft("test-user", draft_id, **kwargs)

    @property
    def sent_payload(self):
        return self.session.patch.call_args.kwargs["json"]


class PartialUpdateTests(UpdateDraftTestBase):
    def test_subject_only_sends_only_subject(self):
        self.session.patch.return_value = graph_response(200, {"id": "D1", "subject": "New subject"})
        result = self.call(subject="New subject")
        self.assertEqual(self.sent_payload, {"subject": "New subject"})
        self.assertEqual(
            result,
            {
                "message_id": "D1",
                "subject": "New subject",
                "isDraft": True,
                "updated_fields": ["subject"],
            },
        )

    def test_importance_only_sends_only_importance(self):
        result = self.call(importance="high")
        self.assertEqual(self.sent_payload, {"importance": "high"})
        self.assertEqual(result["updated_fields"], ["importance"])
        self.assertEqual(result["subject"], "Old subject")

    def test_recipients_are_formatted(self):
        result = self.call(
            to_recipients=["a@example.com", "b@example.com"],
            cc_recipients=["c@example.com"],
            bcc_recipients=["d@example.com"],
        )
        self.assertEqual(
            self.sent_payload,
            {
                "toRecipients": [addr("a@example.com"), addr("b@example.com")],
                "ccRecipients": [addr("c@example.com")],
                "bccRecipients": [addr("d@example.com")],
            },
        )
        self.assertEqual(
            result["updated_fields"], ["to_recipients", "cc_recipients", "bcc_recipients"]
        )

    def test_all_fields_together(self):
        result = self.call(
            subject="S", body="<p>hi</p>", to_recipients=["a@example.com"], importance="low"
        )
        self.assertEqual(
            set(self.sent_payload), {"subject", "body", "toRecipients", "importance"}
        )
        self.assertEqual(
            result["updated_fields"], ["subject", "body", "to_recipients", "importance"]
        )

    def test_unsupplied_fields_are_never_in_the_patch(self):
        self.call(cc_recipients=["c@example.com"])
        self.assertEqual(set(self.sent_payload), {"ccRecipients"})

    def test_empty_subject_is_a_supplied_value(self):
        self.call(subject="")
        self.assertEqual(self.sent_payload, {"subject": ""})

    def test_importance_is_case_insensitive(self):
        self.call(importance=" HIGH ")
        self.assertEqual(self.sent_payload, {"importance": "high"})

    def test_returned_subject_falls_back_to_supplied_when_response_has_none(self):
        self.session.patch.return_value = graph_response(200, {})
        result = self.call(subject="Fallback")
        self.assertEqual(result["subject"], "Fallback")
        self.assertEqual(result["message_id"], "D1")

    def test_patch_response_without_json_body_is_tolerated(self):
        resp = graph_response(204)
        resp.json.side_effect = ValueError("no body")
        self.session.patch.return_value = resp
        result = self.call(subject="X")
        self.assertEqual(result["message_id"], "D1")
        self.assertEqual(result["subject"], "X")


class ClearRecipientsTests(UpdateDraftTestBase):
    def test_empty_list_clears_only_that_field(self):
        result = self.call(cc_recipients=[])
        self.assertEqual(self.sent_payload, {"ccRecipients": []})
        self.assertEqual(result["updated_fields"], ["cc_recipients"])

    def test_empty_list_to_and_bcc(self):
        self.call(to_recipients=[], bcc_recipients=[])
        self.assertEqual(self.sent_payload, {"toRecipients": [], "bccRecipients": []})

    def test_none_leaves_recipients_alone(self):
        self.call(subject="S", to_recipients=None, cc_recipients=None, bcc_recipients=None)
        self.assertEqual(self.sent_payload, {"subject": "S"})


class BodyNormalizationTests(UpdateDraftTestBase):
    def test_markdown_is_converted_to_html_by_default(self):
        self.call(body="Hello **world**")
        sent = self.sent_payload["body"]
        self.assertEqual(sent["contentType"], "HTML")
        self.assertIn("<strong>world</strong>", sent["content"])
        self.assertEqual(sent["content"], outlook.markdown_to_html("Hello **world**"))

    def test_explicit_html_content_type_converts_markdown(self):
        self.call(body="Hello **world**", content_type="HTML")
        self.assertEqual(self.sent_payload["body"]["contentType"], "HTML")
        self.assertIn("<strong>world</strong>", self.sent_payload["body"]["content"])

    def test_html_body_passes_through_unchanged(self):
        html = "  <div>Hello <b>world</b></div>"
        self.call(body=html)
        self.assertEqual(self.sent_payload["body"], {"contentType": "HTML", "content": html})

    def test_text_content_type_is_not_converted(self):
        self.call(body="Hello **world**", content_type="text")
        self.assertEqual(
            self.sent_payload["body"], {"contentType": "Text", "content": "Hello **world**"}
        )

    def test_matches_create_draft_normalization(self):
        create_session = mock.MagicMock()
        create_session.post.return_value = graph_response(201, {"id": "N1"})
        cases = [
            ("Hello **world**", "html"),
            ("<p>already html</p>", "html"),
            ("Hello **world**", "text"),
            ("- a\n- b", "html"),
        ]
        for text, content_type in cases:
            with mock.patch.object(outlook, "get_ms_graph_session", return_value=create_session):
                outlook.create_draft("u", "s", text, content_type=content_type)
            expected = create_session.post.call_args.kwargs["json"]["body"]
            self.call(body=text, content_type=content_type)
            self.assertEqual(self.sent_payload["body"], expected, (text, content_type))

    def test_empty_body_is_sent_as_is(self):
        self.call(body="")
        self.assertEqual(self.sent_payload["body"], {"contentType": "HTML", "content": ""})


class DraftCheckTests(UpdateDraftTestBase):
    def test_draft_is_read_before_patching(self):
        self.call(subject="S")
        self.session.get.assert_called_once()
        self.assertEqual(self.session.get.call_args.args[0], f"{GRAPH}/me/messages/D1")
        self.assertIn("isDraft", self.session.get.call_args.kwargs["params"]["$select"])
        self.session.patch.assert_called_once()

    def test_non_draft_is_refused_and_not_patched(self):
        self.session.get.return_value = graph_response(200, {"id": "M1", "isDraft": False})
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("M1", subject="S")
        self.assertIn("only drafts can be edited", str(ctx.exception))
        self.session.patch.assert_not_called()

    def test_missing_isdraft_flag_is_refused(self):
        self.session.get.return_value = graph_response(200, {"id": "M1"})
        with self.assertRaises(outlook.OutlookError):
            self.call("M1", subject="S")
        self.session.patch.assert_not_called()

    def test_missing_draft_404_uses_existing_not_found_handling(self):
        self.session.get.return_value = graph_error(
            404, "ErrorItemNotFound", "The specified message was not found."
        )
        with self.assertRaises(outlook.MessageNotFoundError):
            self.call("GONE", subject="S")
        self.session.patch.assert_not_called()

    def test_read_error_goes_through_handle_graph_error(self):
        self.session.get.return_value = graph_error(403, "ErrorAccessDenied", "Access is denied.")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call(subject="S")
        self.assertIn("Access is denied.", str(ctx.exception))
        self.session.patch.assert_not_called()

    def test_patch_error_goes_through_handle_graph_error(self):
        self.session.patch.return_value = graph_error(400, "ErrorInvalidRecipients", "Bad recipient.")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call(to_recipients=["a@example.com"])
        self.assertIn("Bad recipient.", str(ctx.exception))

    def test_network_error_on_read_is_wrapped(self):
        self.session.get.side_effect = requests.ConnectionError("down")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call(subject="S")
        self.assertIn("Network error while updating draft", str(ctx.exception))

    def test_network_error_on_patch_is_wrapped(self):
        self.session.patch.side_effect = requests.Timeout("slow")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call(subject="S")
        self.assertIn("Network error while updating draft", str(ctx.exception))


class ValidationTests(UpdateDraftTestBase):
    def assert_rejected_before_graph_call(self, expected_text=None, **kwargs):
        draft_id = kwargs.pop("draft_id", "D1")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call(draft_id, **kwargs)
        if expected_text:
            self.assertIn(expected_text, str(ctx.exception))
        self.session.get.assert_not_called()
        self.session.patch.assert_not_called()

    def test_no_changes_is_refused(self):
        self.assert_rejected_before_graph_call("No changes supplied")

    def test_only_none_values_is_refused(self):
        self.assert_rejected_before_graph_call(
            "No changes supplied",
            subject=None,
            body=None,
            to_recipients=None,
            cc_recipients=None,
            bcc_recipients=None,
            importance=None,
        )

    def test_content_type_alone_is_not_a_change(self):
        self.assert_rejected_before_graph_call("No changes supplied", content_type="text")

    def test_invalid_importance(self):
        self.assert_rejected_before_graph_call("Invalid importance", importance="urgent")

    def test_valid_importance_values(self):
        for value in ("low", "normal", "high"):
            self.call(importance=value)
            self.assertEqual(self.sent_payload, {"importance": value})

    def test_invalid_email_address(self):
        self.assert_rejected_before_graph_call("Invalid email address", to_recipients=["nope"])

    def test_invalid_email_in_cc(self):
        self.assert_rejected_before_graph_call(
            "Invalid email address", cc_recipients=["ok@example.com", "bad"]
        )

    def test_recipients_must_be_a_list(self):
        self.assert_rejected_before_graph_call("must be a list", to_recipients="a@example.com")

    def test_empty_draft_id(self):
        self.assert_rejected_before_graph_call("draft_id is required", draft_id="  ", subject="S")

    def test_none_draft_id(self):
        self.assert_rejected_before_graph_call("draft_id is required", draft_id=None, subject="S")


class UrlEncodingTests(UpdateDraftTestBase):
    def test_draft_id_is_url_encoded_for_read_and_patch(self):
        self.call("AAMk+ab/cd==", subject="S")
        expected = f"{GRAPH}/me/messages/AAMk%2Bab%2Fcd%3D%3D"
        self.assertEqual(self.session.get.call_args.args[0], expected)
        self.assertEqual(self.session.patch.call_args.args[0], expected)


class HandlerRegistrationTests(unittest.TestCase):
    """core.py is scanned with ast for registration, so the decorator args must be literals."""

    @classmethod
    def setUpClass(cls):
        with open(CORE_PATH, encoding="utf-8") as f:
            cls.tree = ast.parse(f.read())
        cls.func = next(
            (
                n
                for n in cls.tree.body
                if isinstance(n, ast.FunctionDef) and n.name == "update_draft_handler"
            ),
            None,
        )

    def decorator_kwargs(self):
        self.assertIsNotNone(self.func, "update_draft_handler is missing from core.py")
        decorators = [
            d
            for d in self.func.decorator_list
            if isinstance(d, ast.Call) and getattr(d.func, "id", None) == "api_tool"
        ]
        self.assertEqual(len(decorators), 1)
        return {kw.arg: kw.value for kw in decorators[0].keywords}

    def test_path_name_description_are_plain_string_literals(self):
        kwargs = self.decorator_kwargs()
        for key in ("path", "name", "description"):
            self.assertIsInstance(kwargs[key], ast.Constant, key)
            self.assertIsInstance(kwargs[key].value, str, key)

    def test_registration_values(self):
        kwargs = self.decorator_kwargs()
        self.assertEqual(kwargs["path"].value, "/microsoft/integrations/update_draft")
        self.assertEqual(kwargs["name"].value, "microsoftUpdateDraft")
        self.assertEqual(
            ast.literal_eval(kwargs["tags"]),
            ["default", "integration", "microsoft_outlook", "microsoft_outlook_write"],
        )

    def test_dispatch_name_matches_last_path_segment(self):
        path = self.decorator_kwargs()["path"].value
        self.assertEqual(f"{path.rsplit('/', 1)[-1]}_handler", self.func.name)

    def test_description_documents_reply_draft_body_replacement(self):
        description = self.decorator_kwargs()["description"].value
        self.assertIn("reply draft", description)
        self.assertIn("microsoftGetMessageDetails", description)
        self.assertIn("not a draft", description)

    def test_parameters_schema(self):
        params = ast.literal_eval(self.decorator_kwargs()["parameters"])
        self.assertEqual(
            set(params["properties"]),
            {
                "draft_id",
                "subject",
                "body",
                "content_type",
                "to_recipients",
                "cc_recipients",
                "bcc_recipients",
                "importance",
            },
        )
        self.assertEqual(params["required"], ["draft_id"])
        self.assertEqual(params["properties"]["content_type"]["enum"], ["text", "html"])
        self.assertEqual(params["properties"]["content_type"]["default"], "html")
        self.assertEqual(params["properties"]["importance"]["enum"], ["low", "normal", "high"])
        for name in ("to_recipients", "cc_recipients", "bcc_recipients"):
            self.assertEqual(params["properties"][name]["type"], "array")

    def test_handler_declares_every_parameter(self):
        # common_handler silently drops any parameter that is not declared.
        params = ast.literal_eval(self.decorator_kwargs()["parameters"])
        calls = [
            n
            for n in ast.walk(self.func)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "common_handler"
        ]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call.args[0].id, "update_draft")
        self.assertEqual({kw.arg for kw in call.keywords}, set(params["properties"]))

    def test_function_is_imported_into_core(self):
        imported = {
            alias.name
            for n in self.tree.body
            if isinstance(n, ast.ImportFrom) and n.module == "integrations.o365.outlook"
            for alias in n.names
        }
        self.assertIn("update_draft", imported)


if __name__ == "__main__":
    unittest.main()
