"""
Unit tests for integrations.o365.outlook.create_mail_folder.

These tests mock the Microsoft Graph session, so they verify the requests we BUILD
and how we handle responses. They do not prove Graph behaves this way (in
particular the exact 409 body shape); that still needs a live smoke test.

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


def folder(folder_id, name, parent="PARENT"):
    return {"id": folder_id, "displayName": name, "parentFolderId": parent}


class CreateMailFolderTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        self.session.get.return_value = graph_response(200, {"value": []})
        patcher = mock.patch.object(outlook, "get_ms_graph_session", return_value=self.session)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, *args, **kwargs):
        return outlook.create_mail_folder("test-user", *args, **kwargs)


class CreateTests(CreateMailFolderTestBase):
    def test_top_level_create(self):
        self.session.post.return_value = graph_response(201, folder("F1", "Denver", "ROOT"))
        result = self.call("Denver")
        self.assertEqual(
            result,
            {"id": "F1", "displayName": "Denver", "parentFolderId": "ROOT", "created": True},
        )
        self.session.post.assert_called_once_with(
            f"{GRAPH}/me/mailFolders", json={"displayName": "Denver"}
        )
        self.session.get.assert_not_called()

    def test_subfolder_create_with_well_known_parent(self):
        self.session.post.return_value = graph_response(201, folder("F2", "Smith", "INBOX_ID"))
        result = self.call("Smith", parent_folder_id="inbox")
        self.assertTrue(result["created"])
        self.session.post.assert_called_once_with(
            f"{GRAPH}/me/mailFolders/inbox/childFolders", json={"displayName": "Smith"}
        )

    def test_parent_id_is_url_encoded(self):
        self.session.post.return_value = graph_response(201, folder("F3", "Smith"))
        self.call("Smith", parent_folder_id="AAMk+ab/cd==")
        self.assertEqual(
            self.session.post.call_args.args[0],
            f"{GRAPH}/me/mailFolders/AAMk%2Bab%2Fcd%3D%3D/childFolders",
        )

    def test_blank_parent_means_top_level(self):
        self.session.post.return_value = graph_response(201, folder("F1", "Denver"))
        self.call("Denver", parent_folder_id="   ")
        self.assertEqual(self.session.post.call_args.args[0], f"{GRAPH}/me/mailFolders")

    def test_name_is_stripped(self):
        self.session.post.return_value = graph_response(201, folder("F1", "Denver"))
        self.call("  Denver  ")
        self.assertEqual(self.session.post.call_args.kwargs["json"], {"displayName": "Denver"})


class AlreadyExistsTests(CreateMailFolderTestBase):
    def setUp(self):
        super().setUp()
        self.session.post.return_value = graph_error(
            409, "ErrorFolderExists", "The specified folder could not be created."
        )

    def test_existing_subfolder_is_returned_not_raised(self):
        self.session.get.return_value = graph_response(
            200, {"value": [folder("A", "Jones"), folder("B", "Smith")]}
        )
        result = self.call("Smith", parent_folder_id="PARENT")
        self.assertEqual(
            result,
            {"id": "B", "displayName": "Smith", "parentFolderId": "PARENT", "created": False},
        )
        url = self.session.get.call_args.args[0]
        params = self.session.get.call_args.kwargs["params"]
        self.assertEqual(url, f"{GRAPH}/me/mailFolders/PARENT/childFolders")
        self.assertEqual(params["includeHiddenFolders"], "true")
        self.assertEqual(params["$top"], 100)

    def test_existing_top_level_folder_lookup_uses_mail_folders(self):
        self.session.get.return_value = graph_response(200, {"value": [folder("A", "Denver", "ROOT")]})
        result = self.call("Denver")
        self.assertFalse(result["created"])
        self.assertEqual(self.session.get.call_args.args[0], f"{GRAPH}/me/mailFolders")

    def test_lookup_is_case_insensitive(self):
        self.session.get.return_value = graph_response(200, {"value": [folder("A", "DENVER")]})
        result = self.call("denver")
        self.assertEqual(result["id"], "A")
        self.assertEqual(result["displayName"], "DENVER")
        self.assertFalse(result["created"])

    def test_lookup_follows_pagination(self):
        next_link = f"{GRAPH}/me/mailFolders/PARENT/childFolders?$top=100&$skip=100"
        self.session.get.side_effect = [
            graph_response(200, {"value": [folder("A", "Other")], "@odata.nextLink": next_link}),
            graph_response(200, {"value": [folder("B", "Smith")]}),
        ]
        result = self.call("Smith", parent_folder_id="PARENT")
        self.assertEqual(result["id"], "B")
        self.assertFalse(result["created"])
        self.assertEqual(self.session.get.call_count, 2)
        second = self.session.get.call_args_list[1]
        self.assertEqual(second.args[0], next_link)
        self.assertIsNone(second.kwargs["params"])

    def test_error_code_without_409_status_is_treated_as_exists(self):
        self.session.post.return_value = graph_error(400, "ErrorFolderExists", "exists")
        self.session.get.return_value = graph_response(200, {"value": [folder("A", "Smith")]})
        self.assertFalse(self.call("Smith")["created"])

    def test_409_with_non_json_body_still_looks_up_existing(self):
        resp = graph_response(409)
        resp.json.side_effect = ValueError("not json")
        self.session.post.return_value = resp
        self.session.get.return_value = graph_response(200, {"value": [folder("A", "Smith")]})
        self.assertFalse(self.call("Smith")["created"])

    def test_exists_but_lookup_finds_nothing_raises_clear_error(self):
        self.session.get.return_value = graph_response(200, {"value": [folder("A", "Other")]})
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("Smith", parent_folder_id="PARENT")
        message = str(ctx.exception)
        self.assertIn("Smith", message)
        self.assertIn("no existing folder", message)
        self.assertIn("The specified folder could not be created.", message)

    def test_lookup_failure_goes_through_handle_graph_error(self):
        self.session.get.return_value = graph_error(403, "ErrorAccessDenied", "Access is denied.")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("Smith")
        self.assertIn("Access is denied.", str(ctx.exception))


class ErrorHandlingTests(CreateMailFolderTestBase):
    def test_non_conflict_error_goes_through_handle_graph_error(self):
        self.session.post.return_value = graph_error(403, "ErrorAccessDenied", "Access is denied.")
        with mock.patch.object(
            outlook, "handle_graph_error", side_effect=outlook.OutlookError("boom")
        ) as handler:
            with self.assertRaises(outlook.OutlookError):
                self.call("Smith")
        handler.assert_called_once_with(self.session.post.return_value)
        self.session.get.assert_not_called()

    def test_non_conflict_error_message_is_surfaced(self):
        self.session.post.return_value = graph_error(400, "ErrorInvalidIdMalformed", "Id is malformed.")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("Smith", parent_folder_id="bad")
        self.assertIn("Id is malformed.", str(ctx.exception))
        self.session.get.assert_not_called()

    def test_network_error_on_create_is_wrapped(self):
        self.session.post.side_effect = requests.ConnectionError("down")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("Smith")
        self.assertIn("Network error while creating mail folder", str(ctx.exception))

    def test_network_error_on_lookup_is_wrapped(self):
        self.session.post.return_value = graph_error(409, "ErrorFolderExists", "exists")
        self.session.get.side_effect = requests.Timeout("slow")
        with self.assertRaises(outlook.OutlookError) as ctx:
            self.call("Smith")
        self.assertIn("Network error while creating mail folder", str(ctx.exception))


class ValidationTests(CreateMailFolderTestBase):
    def assert_rejected(self, name):
        with self.assertRaises(outlook.OutlookError):
            self.call(name)
        self.session.post.assert_not_called()
        self.session.get.assert_not_called()

    def test_empty_name(self):
        self.assert_rejected("")

    def test_whitespace_name(self):
        self.assert_rejected("   ")

    def test_none_name(self):
        self.assert_rejected(None)

    def test_non_string_name(self):
        self.assert_rejected(123)

    def test_overlong_name(self):
        self.assert_rejected("x" * (outlook.MAX_MAIL_FOLDER_NAME_LENGTH + 1))

    def test_max_length_name_is_accepted(self):
        name = "x" * outlook.MAX_MAIL_FOLDER_NAME_LENGTH
        self.session.post.return_value = graph_response(201, folder("F", name))
        self.assertTrue(self.call(name)["created"])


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
                if isinstance(n, ast.FunctionDef) and n.name == "create_mail_folder_handler"
            ),
            None,
        )

    def decorator_kwargs(self):
        self.assertIsNotNone(self.func, "create_mail_folder_handler is missing from core.py")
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
        self.assertEqual(kwargs["path"].value, "/microsoft/integrations/create_mail_folder")
        self.assertEqual(kwargs["name"].value, "microsoftCreateMailFolder")
        self.assertEqual(kwargs["method"].value if "method" in kwargs else "POST", "POST")
        self.assertEqual(
            ast.literal_eval(kwargs["tags"]),
            ["default", "integration", "microsoft_outlook", "microsoft_outlook_write"],
        )

    def test_dispatch_name_matches_last_path_segment(self):
        path = self.decorator_kwargs()["path"].value
        self.assertEqual(f"{path.rsplit('/', 1)[-1]}_handler", self.func.name)

    def test_description_mentions_move_and_existing_folder(self):
        description = self.decorator_kwargs()["description"].value
        self.assertIn("microsoftMoveMessage", description)
        self.assertIn("already exists", description)

    def test_parameters_schema(self):
        params = ast.literal_eval(self.decorator_kwargs()["parameters"])
        self.assertEqual(set(params["properties"]), {"folder_name", "parent_folder_id"})
        self.assertEqual(params["required"], ["folder_name"])

    def test_handler_declares_every_parameter(self):
        # common_handler silently drops any parameter that is not declared.
        calls = [
            n
            for n in ast.walk(self.func)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "common_handler"
        ]
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call.args[0].id, "create_mail_folder")
        self.assertEqual({kw.arg for kw in call.keywords}, {"folder_name", "parent_folder_id"})

    def test_function_is_imported_into_core(self):
        imported = {
            alias.name
            for n in self.tree.body
            if isinstance(n, ast.ImportFrom) and n.module == "integrations.o365.outlook"
            for alias in n.names
        }
        self.assertIn("create_mail_folder", imported)


if __name__ == "__main__":
    unittest.main()
