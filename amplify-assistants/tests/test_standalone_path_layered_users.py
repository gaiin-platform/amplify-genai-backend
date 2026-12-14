"""add_assistant_path must save only validated users on layered assistant paths."""
import importlib.util
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).parents[1] / "service" / "standalone_ast_path.py"


def _passthrough(*args, **kwargs):
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]
    return lambda fn: fn


def _stub(name, **attrs):
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def load_module(valid_users):
    _stub("boto3", resource=mock.MagicMock(), client=mock.MagicMock())
    _stub("boto3.dynamodb")
    _stub("boto3.dynamodb.conditions", Key=mock.MagicMock())
    _stub("pycommon")
    _stub("pycommon.const", APIAccessType=mock.MagicMock())
    _stub("pycommon.api")
    _stub("pycommon.api.amplify_users", are_valid_amplify_users=mock.MagicMock(return_value=(valid_users, ["bad"])))
    _stub("pycommon.logger", getLogger=lambda *_: mock.MagicMock())
    _stub("pycommon.api.amplify_groups", verify_member_of_ast_admin_group=mock.MagicMock(), verify_user_in_amp_group=mock.MagicMock())
    _stub("pycommon.api.data_sources", translate_user_data_sources_to_hash_data_sources=mock.MagicMock())
    _stub("pycommon.api.ops", api_tool=_passthrough)
    _stub("pycommon.decorators", required_env_vars=_passthrough)
    _stub("pycommon.dal.providers.aws.resource_perms", DynamoDBOperation=mock.MagicMock())
    for parent in ("pycommon.dal", "pycommon.dal.providers", "pycommon.dal.providers.aws"):
        _stub(parent)
    _stub("pycommon.authz", validated=_passthrough, setup_validated=mock.MagicMock(), add_api_access_types=mock.MagicMock())
    _stub("schemata")
    _stub("schemata.schema_validation_rules", rules={})
    _stub("schemata.permissions", get_permission_checker=mock.MagicMock())
    _stub("pycommon.encoders", CustomPydanticJSONEncoder=json.JSONEncoder)
    _stub("service")
    _stub(
        "service.core",
        assistant_file_keys=mock.MagicMock(),
        check_user_can_update_assistant=mock.MagicMock(),
        get_most_recent_assistant_version=mock.MagicMock(),
        grant_file_read_access=mock.MagicMock(),
        is_group_sys_user=mock.MagicMock(return_value=False),
        save_assistant=mock.MagicMock(),
        update_assistant_latest_alias=mock.MagicMock(),
    )
    spec = importlib.util.spec_from_file_location("standalone_ast_path_under_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LayeredPathUsersTests(unittest.TestCase):
    def test_layered_path_saves_only_validated_users(self):
        module = load_module(valid_users=["good@x.edu"])
        with mock.patch.object(module, "_add_layered_ast_path", return_value={"success": True}) as helper:
            module.add_assistant_path(
                {}, None, "owner@x.edu", "add",
                {
                    "access_token": "tok",
                    "data": {
                        "astPath": "my-path",
                        "assistantId": "astr/abc",
                        "isPublic": False,
                        "accessTo": {"users": ["good@x.edu", "bad"], "amplifyGroups": ["g1"]},
                    },
                },
            )
        access_to = helper.call_args.args[3]
        self.assertEqual(access_to["users"], ["good@x.edu"])
        self.assertEqual(access_to["amplifyGroups"], ["g1"])


if __name__ == "__main__":
    unittest.main()
