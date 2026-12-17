"""
Unit tests for the Microsoft token refresh path (#384):
  - auth.oauth.refresh_integration_token_with_status
  - integrations.oauth.get_user_credentials

AWS, pycommon and the integrations service are stubbed, so these verify how we call
DynamoDB and how we react to refresh results. They do not prove DynamoDB or the
refresh endpoint behave as described.

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import importlib.util
import os
import sys
import time
import types
import unittest
from unittest import mock

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


def _passthrough_decorator(*_args, **_kwargs):
    return lambda fn: fn


def _load(real_name, rel_path, stubs):
    """Load a source file under a private module name with `stubs` in sys.modules.

    Other test files replace integrations.oauth in sys.modules with a stub, so the
    real file is loaded explicitly instead of imported.
    """
    path = os.path.join(SERVICE_ROOT, rel_path)
    spec = importlib.util.spec_from_file_location(real_name, path)
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, stubs):
        spec.loader.exec_module(mod)
    return mod


def _logger_stub():
    return _module("pycommon.logger", getLogger=lambda name: mock.MagicMock())


def load_auth_oauth():
    return _load(
        "auth_oauth_under_test",
        os.path.join("auth", "oauth.py"),
        {"pycommon": _module("pycommon"), "pycommon.logger": _logger_stub()},
    )


def load_integrations_oauth(auth_stub):
    resource_perms = _module(
        "pycommon.dal.providers.aws.resource_perms",
        DynamoDBOperation=mock.MagicMock(),
        SSMOperation=mock.MagicMock(),
    )
    stubs = {
        "pycommon": _module("pycommon"),
        "pycommon.logger": _logger_stub(),
        "pycommon.api": _module("pycommon.api"),
        "pycommon.api.secrets": _module("pycommon.api.secrets", get_secret_parameter=mock.MagicMock()),
        "pycommon.api.auth_admin": _module("pycommon.api.auth_admin", verify_user_as_admin=mock.MagicMock()),
        "pycommon.authz": _module(
            "pycommon.authz", validated=_passthrough_decorator, setup_validated=mock.MagicMock()
        ),
        "pycommon.decorators": _module("pycommon.decorators", required_env_vars=_passthrough_decorator),
        "pycommon.dal": _module("pycommon.dal"),
        "pycommon.dal.providers": _module("pycommon.dal.providers"),
        "pycommon.dal.providers.aws": _module("pycommon.dal.providers.aws"),
        "pycommon.dal.providers.aws.resource_perms": resource_perms,
        "auth": _module("auth"),
        "auth.oauth": auth_stub,
        "auth.oauth_encryption": _module("auth.oauth_encryption", decrypt_oauth_data=lambda c: c),
        "schemata": _module("schemata"),
        "schemata.schema_validation_rules": _module("schemata.schema_validation_rules", rules={}),
        "schemata.permissions": _module("schemata.permissions", get_permission_checker=mock.MagicMock()),
    }
    return _load("integrations.oauth_under_test", os.path.join("integrations", "oauth.py"), stubs)


def _response(status=200, body=None):
    resp = mock.MagicMock()
    resp.status_code = status
    resp.json.return_value = body
    resp.content = b""
    return resp


class RefreshIntegrationTokenWithStatusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.auth = load_auth_oauth()

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"API_BASE_URL": "https://api.example"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _call(self, response=None, error=None):
        with mock.patch.object(self.auth.requests, "post") as post:
            if error:
                post.side_effect = error
            else:
                post.return_value = response
            return self.auth.refresh_integration_token_with_status("tok", "microsoft_outlook")

    def test_success(self):
        result = self._call(_response(200, {"success": True}))
        self.assertEqual(result, {"success": True, "reauth_required": False, "message": None})

    def test_reauth_required_is_passed_through(self):
        result = self._call(
            _response(200, {"success": False, "reauth_required": True, "message": "invalid_grant"})
        )
        self.assertFalse(result["success"])
        self.assertTrue(result["reauth_required"])
        self.assertEqual(result["message"], "invalid_grant")

    def test_transient_failure_is_not_reauth(self):
        result = self._call(_response(200, {"success": False, "message": "Error storing OAuth credentials."}))
        self.assertFalse(result["success"])
        self.assertFalse(result["reauth_required"])

    def test_non_200_is_failure_even_if_body_says_success(self):
        result = self._call(_response(502, {"success": True}))
        self.assertFalse(result["success"])

    def test_request_exception_is_failure_not_reauth(self):
        result = self._call(error=RuntimeError("connection reset"))
        self.assertFalse(result["success"])
        self.assertFalse(result["reauth_required"])
        self.assertIn("connection reset", result["message"])

    def test_bool_wrapper_is_unchanged(self):
        with mock.patch.object(
            self.auth,
            "refresh_integration_token_with_status",
            return_value={"success": True, "reauth_required": False, "message": None},
        ):
            self.assertIs(self.auth.refresh_integration_token("tok", "x"), True)
        with mock.patch.object(
            self.auth,
            "refresh_integration_token_with_status",
            return_value={"success": False, "reauth_required": True, "message": "x"},
        ):
            self.assertIs(self.auth.refresh_integration_token("tok", "x"), False)


class GetUserCredentialsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.auth_stub = _module(
            "auth.oauth",
            refresh_integration_token_with_status=mock.MagicMock(),
            get_user_integrations_with_status=mock.MagicMock(),
        )
        cls.oauth = load_integrations_oauth(cls.auth_stub)

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OAUTH_USER_TABLE": "oauth-users"})
        patcher.start()
        self.addCleanup(patcher.stop)

        self.refresh = mock.MagicMock()
        self.table = mock.MagicMock()
        resource = mock.MagicMock()
        resource.Table.return_value = self.table
        for target, new in (
            (self.oauth, {"refresh_integration_token_with_status": self.refresh}),
            (self.oauth.boto3, {"resource": mock.MagicMock(return_value=resource)}),
        ):
            for name, value in new.items():
                p = mock.patch.object(target, name, value)
                p.start()
                self.addCleanup(p.stop)

    @staticmethod
    def _item(expires_in):
        return {
            "Item": {
                "integrations": {
                    "microsoft_outlook": {"token": "t", "expires_at": int(time.time()) + expires_in}
                }
            }
        }

    def _get(self):
        return self.oauth.get_user_credentials(
            "user@example.com", "microsoft_outlook", "access", available_integrations=["microsoft_outlook"]
        )

    def test_reads_are_strongly_consistent(self):
        self.table.get_item.return_value = self._item(+3600)
        self._get()
        self.table.get_item.assert_called_once_with(
            Key={"user_integration": "user@example.com/microsoft"}, ConsistentRead=True
        )

    def test_refresh_then_reread_returns_fresh_credentials(self):
        self.table.get_item.side_effect = [self._item(-60), self._item(+3600)]
        self.refresh.return_value = {"success": True, "reauth_required": False, "message": None}
        creds = self._get()
        self.assertEqual(creds["token"], "t")
        self.assertEqual(self.refresh.call_count, 1)
        for call in self.table.get_item.call_args_list:
            self.assertTrue(call.kwargs.get("ConsistentRead"))

    def test_revoked_refresh_token_raises_reconnect_error_without_retrying(self):
        self.table.get_item.return_value = self._item(-60)
        self.refresh.return_value = {"success": False, "reauth_required": True, "message": "invalid_grant"}
        with self.assertRaises(self.oauth.IntegrationDisconnectedError) as ctx:
            self._get()
        self.assertIsInstance(ctx.exception, self.oauth.MissingCredentialsError)
        self.assertIn(self.oauth.RECONNECT_REQUIRED_MARKER, str(ctx.exception))
        self.assertEqual(self.refresh.call_count, 1)
        self.assertEqual(self.table.get_item.call_count, 1)

    def test_transient_refresh_failure_is_not_a_reconnect_error(self):
        self.table.get_item.return_value = self._item(-60)
        self.refresh.return_value = {"success": False, "reauth_required": False, "message": "boom"}
        with self.assertRaises(Exception) as ctx:
            self._get()
        self.assertNotIsInstance(ctx.exception, self.oauth.MissingCredentialsError)
        self.assertNotIn(self.oauth.RECONNECT_REQUIRED_MARKER, str(ctx.exception))
        self.assertIn("boom", str(ctx.exception))

    def test_still_expired_after_refresh_exhausts_retries(self):
        self.table.get_item.return_value = self._item(-60)
        self.refresh.return_value = {"success": True, "reauth_required": False, "message": None}
        with self.assertRaises(Exception) as ctx:
            self._get()
        self.assertIn("after 2 retries", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
