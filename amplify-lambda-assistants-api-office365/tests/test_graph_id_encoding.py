"""
Unit tests for URL-encoding of Graph message/attachment ids in outlook.py and
shared_inbox.py (#380).

The Graph session is mocked; these tests check the request URLs we BUILD. They do not
prove Graph accepts the encoded form (that needs a live smoke test with a message
whose id contains "+", "/" or "=").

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

    # attachment_staging pulls in boto3/AWS; these tests do not exercise it.
    if "integrations.o365.attachment_staging" not in sys.modules:
        staging_mod = types.ModuleType("integrations.o365.attachment_staging")
        staging_mod.stage_attachment_in_s3 = mock.MagicMock()
        staging_mod.staged_attachment_note = mock.MagicMock()
        sys.modules["integrations.o365.attachment_staging"] = staging_mod


_install_stubs()
from integrations.o365 import outlook, shared_inbox  # noqa: E402
from integrations.o365.graph_path import encode_path_id  # noqa: E402

# Characters that occur in real Graph ids and must not reach the URL path raw.
MESSAGE_ID = "AAMkAGI2+TG0/gAAA=="
ATTACHMENT_ID = "AAMkAGI2+ATT/zzz="
ENC_MESSAGE_ID = "AAMkAGI2%2BTG0%2FgAAA%3D%3D"
ENC_ATTACHMENT_ID = "AAMkAGI2%2BATT%2Fzzz%3D"
MAILBOX = "support@example.com"


def ok_response(body=None):
    resp = mock.MagicMock()
    resp.status_code = 200
    resp.ok = True
    resp.json.return_value = body if body is not None else {}
    resp.text = json.dumps(body or {})
    resp.content = b""
    resp.headers = {}
    return resp


def requested_urls(session):
    urls = []
    for verb in ("get", "post", "patch", "put", "delete"):
        for call in getattr(session, verb).call_args_list:
            if call.args:
                urls.append(call.args[0])
            elif "url" in call.kwargs:
                urls.append(call.kwargs["url"])
    return urls


class EncodePathIdTest(unittest.TestCase):
    def test_reserved_characters_are_encoded(self):
        self.assertEqual(encode_path_id(MESSAGE_ID), ENC_MESSAGE_ID)
        self.assertEqual(encode_path_id("a b?c#d"), "a%20b%3Fc%23d")

    def test_plain_id_is_unchanged(self):
        self.assertEqual(encode_path_id("AAMkAGI2-TG0_gAAA"), "AAMkAGI2-TG0_gAAA")

    def test_non_string_is_stringified(self):
        self.assertEqual(encode_path_id(123), "123")


class IdEncodingTestBase(unittest.TestCase):
    module = None

    def setUp(self):
        self.session = mock.MagicMock()
        for verb in ("get", "post", "patch", "put", "delete"):
            getattr(self.session, verb).return_value = ok_response({"id": "X", "value": []})
        patcher = mock.patch.object(self.module, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_and_collect(self, fn, *args, **kwargs):
        """Call fn, ignoring failures after the request (the mocked bodies are minimal),
        and return the URLs that were requested."""
        try:
            fn(*args, **kwargs)
        except Exception:
            pass
        return requested_urls(self.session)

    def assert_message_urls_encoded(self, urls, expect_attachment=False):
        message_urls = [u for u in urls if "/messages/" in u]
        self.assertTrue(message_urls, f"no message URL was requested: {urls}")
        for url in message_urls:
            self.assertIn(f"/messages/{ENC_MESSAGE_ID}", url)
            self.assertNotIn(MESSAGE_ID, url)
            self.assertNotIn("+", url.split("?")[0])
            if expect_attachment:
                self.assertIn(f"/attachments/{ENC_ATTACHMENT_ID}", url)
                self.assertNotIn(ATTACHMENT_ID, url)


class OutlookIdEncodingTests(IdEncodingTestBase):
    module = outlook

    def test_message_scoped_operations(self):
        user = "u"
        cases = {
            "get_message_details": (outlook.get_message_details, (user, MESSAGE_ID), {}),
            "delete_message": (outlook.delete_message, (user, MESSAGE_ID), {"access_token": "t"}),
            "get_attachments": (outlook.get_attachments, (user, MESSAGE_ID), {}),
            "update_message": (outlook.update_message, (user, MESSAGE_ID, {"isRead": True}), {}),
            "send_draft": (outlook.send_draft, (user, MESSAGE_ID), {}),
            "reply_to_message": (outlook.reply_to_message, (user, MESSAGE_ID, "c"), {}),
            "reply_all_message": (outlook.reply_all_message, (user, MESSAGE_ID, "c"), {}),
            "forward_message": (outlook.forward_message, (user, MESSAGE_ID, "c", ["a@b.com"]), {}),
            "move_message": (outlook.move_message, (user, MESSAGE_ID, "Archive"), {}),
            "add_attachment": (
                outlook.add_attachment,
                (user, MESSAGE_ID, "n.txt", "text/plain", "aGk="),
                {},
            ),
        }
        for name, (fn, args, kwargs) in cases.items():
            with self.subTest(name):
                for verb in ("get", "post", "patch", "put", "delete"):
                    getattr(self.session, verb).reset_mock()
                urls = self.run_and_collect(fn, *args, **kwargs)
                self.assert_message_urls_encoded(urls)

    def test_attachment_scoped_operations(self):
        for name, fn in (
            ("download_attachment", outlook.download_attachment),
            ("delete_attachment", outlook.delete_attachment),
        ):
            with self.subTest(name):
                for verb in ("get", "post", "patch", "put", "delete"):
                    getattr(self.session, verb).reset_mock()
                urls = self.run_and_collect(fn, "u", MESSAGE_ID, ATTACHMENT_ID)
                self.assert_message_urls_encoded(urls, expect_attachment=True)

    def test_update_draft_reply_path_encodes_ids(self):
        # create_draft with reply_to_message_id goes through createReply and then PATCHes the draft
        self.session.post.return_value = ok_response({"id": "DRAFT+/=id"})
        urls = self.run_and_collect(
            outlook.create_draft,
            "u",
            "s",
            "b",
            reply_to_message_id=MESSAGE_ID,
        )
        reply_urls = [u for u in urls if "createReply" in u]
        self.assertTrue(reply_urls, urls)
        self.assertIn(f"/messages/{ENC_MESSAGE_ID}/createReply", reply_urls[0])
        patch_urls = [u for u in urls if u.endswith("DRAFT%2B%2F%3Did")]
        self.assertTrue(patch_urls, urls)


class SharedMailboxIdEncodingTests(IdEncodingTestBase):
    module = shared_inbox

    def test_message_scoped_operations(self):
        cases = {
            "get_shared_mailbox_message": (shared_inbox.get_shared_mailbox_message, (MAILBOX, MESSAGE_ID)),
            "get_shared_mailbox_attachments": (shared_inbox.get_shared_mailbox_attachments, (MAILBOX, MESSAGE_ID)),
            "delete_shared_mailbox_draft": (shared_inbox.delete_shared_mailbox_draft, (MAILBOX, MESSAGE_ID)),
            "move_shared_mailbox_message": (shared_inbox.move_shared_mailbox_message, (MAILBOX, MESSAGE_ID, "Archive")),
            "add_shared_mailbox_draft_attachment": (
                shared_inbox.add_shared_mailbox_draft_attachment,
                (MAILBOX, MESSAGE_ID, "n.txt", "text/plain", "aGk="),
            ),
        }
        for name, (fn, args) in cases.items():
            with self.subTest(name):
                for verb in ("get", "post", "patch", "put", "delete"):
                    getattr(self.session, verb).reset_mock()
                urls = self.run_and_collect(fn, "u", *args)
                self.assert_message_urls_encoded(urls)

    def test_download_attachment(self):
        urls = self.run_and_collect(
            shared_inbox.download_shared_mailbox_attachment, "u", MAILBOX, MESSAGE_ID, ATTACHMENT_ID
        )
        self.assert_message_urls_encoded(urls, expect_attachment=True)


if __name__ == "__main__":
    unittest.main()
