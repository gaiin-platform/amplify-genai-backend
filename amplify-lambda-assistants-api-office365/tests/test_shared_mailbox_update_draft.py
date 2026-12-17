"""
Unit tests for integrations.o365.shared_inbox.update_shared_mailbox_draft and its
registration in service/core.py.

These tests mock the Microsoft Graph session, so they verify the requests we BUILD
and how we handle responses. They do not prove Graph accepts the PATCH payloads or
the immutable-id header on a real shared mailbox; that still needs a live smoke test.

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

    oauth_mod = types.ModuleType("integrations.oauth")
    oauth_mod.get_ms_graph_session = mock.MagicMock()
    sys.modules["integrations.oauth"] = oauth_mod

    # attachment_staging pulls in boto3/AWS; update_shared_mailbox_draft does not use it.
    staging_mod = types.ModuleType("integrations.o365.attachment_staging")
    staging_mod.stage_attachment_in_s3 = mock.MagicMock()
    staging_mod.staged_attachment_note = mock.MagicMock()
    sys.modules.setdefault("integrations.o365.attachment_staging", staging_mod)


_install_stubs()
from integrations.o365 import shared_inbox  # noqa: E402

GRAPH = shared_inbox.GRAPH_ENDPOINT
IMMUTABLE = {"Prefer": 'IdType="ImmutableId"'}
MAILBOX = "support@example.com"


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


class UpdateSharedDraftTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = graph_response(
            200, {"id": "D1", "isDraft": True, "subject": "Old subject"}
        )
        self.session.patch.return_value = graph_response(
            200, {"id": "D1", "isDraft": True, "subject": "Old subject"}
        )
        patcher = mock.patch.object(shared_inbox, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, draft_id="D1", mailbox=MAILBOX, **kwargs):
        return shared_inbox.update_shared_mailbox_draft("test-user", mailbox, draft_id, **kwargs)

    @property
    def sent_payload(self):
        return self.session.patch.call_args.kwargs["json"]


class PartialUpdateTests(UpdateSharedDraftTestBase):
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
        result = self.call(importance="HIGH")
        self.assertEqual(self.sent_payload, {"importance": "high"})
        self.assertEqual(result["updated_fields"], ["importance"])
        self.assertEqual(result["subject"], "Old subject")

    def test_recipients_are_formatted(self):
        result = self.call(
            to_recipients=["a@example.com"],
            cc_recipients=["b@example.com", "c@example.com"],
            bcc_recipients=["d@example.com"],
        )
        self.assertEqual(
            self.sent_payload,
            {
                "toRecipients": [addr("a@example.com")],
                "ccRecipients": [addr("b@example.com"), addr("c@example.com")],
                "bccRecipients": [addr("d@example.com")],
            },
        )
        self.assertEqual(
            result["updated_fields"], ["to_recipients", "cc_recipients", "bcc_recipients"]
        )

    def test_unsupplied_fields_are_never_sent(self):
        self.call(subject="S")
        self.assertEqual(set(self.sent_payload), {"subject"})

    def test_empty_recipient_list_clears_only_that_field(self):
        result = self.call(cc_recipients=[])
        self.assertEqual(self.sent_payload, {"ccRecipients": []})
        self.assertEqual(result["updated_fields"], ["cc_recipients"])

    def test_empty_subject_is_a_real_change(self):
        self.call(subject="")
        self.assertEqual(self.sent_payload, {"subject": ""})


class BodyTests(UpdateSharedDraftTestBase):
    def test_markdown_is_converted_to_html_by_default(self):
        self.call(body="Hello **there**")
        body = self.sent_payload["body"]
        self.assertEqual(body["contentType"], "HTML")
        self.assertIn("<strong>there</strong>", body["content"])

    def test_html_body_is_passed_through(self):
        self.call(body="<p>Hello</p>")
        self.assertEqual(self.sent_payload["body"], {"contentType": "HTML", "content": "<p>Hello</p>"})

    def test_text_content_type_is_not_converted(self):
        self.call(body="Hello **there**", content_type="text")
        self.assertEqual(
            self.sent_payload["body"], {"contentType": "Text", "content": "Hello **there**"}
        )

    def test_empty_body_is_allowed(self):
        result = self.call(body="")
        self.assertEqual(self.sent_payload["body"], {"contentType": "HTML", "content": ""})
        self.assertEqual(result["updated_fields"], ["body"])


class NotADraftAndMissingTests(UpdateSharedDraftTestBase):
    def test_refuses_a_message_that_is_not_a_draft(self):
        self.session.get.return_value = graph_response(200, {"id": "M1", "isDraft": False})
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.call(draft_id="M1", subject="x")
        self.assertIn("not a draft", str(ctx.exception))
        self.session.patch.assert_not_called()

    def test_refuses_when_is_draft_is_missing(self):
        self.session.get.return_value = graph_response(200, {"id": "M1"})
        with self.assertRaises(shared_inbox.SharedInboxError):
            self.call(subject="x")
        self.session.patch.assert_not_called()

    def test_missing_draft_raises_not_found(self):
        self.session.get.return_value = graph_error(404, "ErrorItemNotFound", "gone")
        with self.assertRaises(shared_inbox.SharedMessageNotFoundError):
            self.call(subject="x")
        self.session.patch.assert_not_called()

    def test_draft_deleted_between_read_and_patch(self):
        self.session.patch.return_value = graph_error(404, "ErrorItemNotFound", "gone")
        with self.assertRaises(shared_inbox.SharedMessageNotFoundError):
            self.call(subject="x")

    def test_access_denied_gives_shared_mailbox_message(self):
        self.session.get.return_value = graph_error(403, "ErrorAccessDenied", "denied")
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.call(subject="x")
        self.assertIn("Full Access", str(ctx.exception))

    def test_patch_failure_is_reported(self):
        self.session.patch.return_value = graph_error(400, "ErrorInvalidRecipients", "bad recipient")
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.call(to_recipients=["a@example.com"])
        self.assertIn("bad recipient", str(ctx.exception))

    def test_network_error_is_wrapped(self):
        self.session.get.side_effect = requests.ConnectionError("boom")
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.call(subject="x")
        self.assertIn("Network error", str(ctx.exception))


class ValidationTests(UpdateSharedDraftTestBase):
    def assert_rejected_without_graph_calls(self, **kwargs):
        with self.assertRaises(shared_inbox.SharedInboxError):
            self.call(**kwargs)
        self.session.get.assert_not_called()
        self.session.patch.assert_not_called()

    def test_empty_change_set_is_refused(self):
        with self.assertRaises(shared_inbox.SharedInboxError) as ctx:
            self.call()
        self.assertIn("No changes supplied", str(ctx.exception))
        self.session.get.assert_not_called()

    def test_missing_draft_id(self):
        for bad in ("", "   ", None):
            self.assert_rejected_without_graph_calls(draft_id=bad, subject="x")

    def test_missing_or_invalid_mailbox(self):
        for bad in ("", None, "not-an-address"):
            self.assert_rejected_without_graph_calls(mailbox=bad, subject="x")

    def test_invalid_recipient(self):
        self.assert_rejected_without_graph_calls(to_recipients=["nope"])

    def test_recipients_must_be_a_list(self):
        self.assert_rejected_without_graph_calls(to_recipients="a@example.com")

    def test_invalid_importance(self):
        self.assert_rejected_without_graph_calls(importance="urgent")


class RequestShapeTests(UpdateSharedDraftTestBase):
    def test_read_and_patch_use_shared_mailbox_path_and_immutable_header(self):
        self.call(subject="x")
        expected = f"{GRAPH}/users/{MAILBOX}/messages/D1"
        get_call = self.session.get.call_args
        patch_call = self.session.patch.call_args
        self.assertEqual(get_call.args[0], expected)
        self.assertEqual(patch_call.args[0], expected)
        self.assertEqual(get_call.kwargs["headers"], IMMUTABLE)
        self.assertEqual(patch_call.kwargs["headers"], IMMUTABLE)
        self.assertEqual(get_call.kwargs["params"], {"$select": "id,isDraft,subject"})

    def test_draft_id_and_mailbox_are_url_encoded(self):
        self.call(draft_id="AAMk+ab/cd==", mailbox="odd name+tag@example.com", subject="x")
        expected = f"{GRAPH}/users/odd%20name%2Btag@example.com/messages/AAMk%2Bab%2Fcd%3D%3D"
        self.assertEqual(self.session.get.call_args.args[0], expected)
        self.assertEqual(self.session.patch.call_args.args[0], expected)

    def test_access_token_is_used_for_the_session(self):
        with mock.patch.object(
            shared_inbox, "get_ms_graph_session", return_value=self.session
        ) as get_session:
            self.call(subject="x", access_token="tok")
        get_session.assert_called_once_with("test-user", "microsoft_exchange", "tok")

    def test_empty_patch_response_body_falls_back_to_read_values(self):
        patched = graph_response(204)
        patched.json.side_effect = ValueError("no body")
        self.session.patch.return_value = patched
        result = self.call(subject="New")
        self.assertEqual(result["message_id"], "D1")
        self.assertEqual(result["subject"], "New")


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
                if isinstance(n, ast.FunctionDef) and n.name == "update_shared_mailbox_draft_handler"
            ),
            None,
        )

    def decorator_kwargs(self):
        self.assertIsNotNone(self.func, "update_shared_mailbox_draft_handler is missing from core.py")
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
        self.assertEqual(kwargs["path"].value, "/microsoft/integrations/update_shared_mailbox_draft")
        self.assertEqual(kwargs["name"].value, "microsoftUpdateSharedMailboxDraft")
        self.assertEqual(
            ast.literal_eval(kwargs["tags"]),
            ["default", "integration", "microsoft_exchange", "microsoft_exchange_write"],
        )

    def test_dispatch_name_matches_last_path_segment(self):
        path = self.decorator_kwargs()["path"].value
        self.assertEqual(f"{path.rsplit('/', 1)[-1]}_handler", self.func.name)

    def test_description_documents_draft_only_and_reply_body_replacement(self):
        description = self.decorator_kwargs()["description"].value
        self.assertIn("not a draft", description)
        self.assertIn("reply draft", description)

    def test_parameters_schema(self):
        params = ast.literal_eval(self.decorator_kwargs()["parameters"])
        self.assertEqual(
            set(params["properties"]),
            {
                "mailbox_email",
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
        self.assertEqual(params["required"], ["mailbox_email", "draft_id"])
        self.assertEqual(params["properties"]["content_type"]["enum"], ["text", "html"])
        self.assertEqual(params["properties"]["content_type"]["default"], "html")
        self.assertEqual(params["properties"]["importance"]["enum"], ["low", "normal", "high"])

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
        self.assertEqual(call.args[0].id, "update_shared_mailbox_draft")
        self.assertEqual({kw.arg for kw in call.keywords}, set(params["properties"]))

    def test_function_is_imported_into_core(self):
        imported = {
            alias.name
            for n in self.tree.body
            if isinstance(n, ast.ImportFrom) and n.module == "integrations.o365.shared_inbox"
            for alias in n.names
        }
        self.assertIn("update_shared_mailbox_draft", imported)

    def test_no_new_oauth_scope_needed(self):
        scopes_path = os.path.join(
            SERVICE_ROOT, "..", "amplify-lambda-assistants-api", "integrations", "scopes.py"
        )
        with open(scopes_path, encoding="utf-8") as f:
            self.assertIn("Mail.ReadWrite.Shared", f.read())


if __name__ == "__main__":
    unittest.main()
