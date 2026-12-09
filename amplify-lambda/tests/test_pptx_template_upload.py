import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote_plus

LAMBDA_ROOT = Path(__file__).parents[1]


def load_core():
    """Load powerpoints.core with boto3 and the project-only imports stubbed."""
    s3 = Mock(name="s3")
    table = Mock(name="admin_table")
    table.get_item.return_value = {}
    boto3 = types.SimpleNamespace(
        client=Mock(return_value=s3),
        resource=Mock(return_value=types.SimpleNamespace(Table=Mock(return_value=table))),
    )
    botocore = types.ModuleType("botocore")
    exceptions = types.ModuleType("botocore.exceptions")

    class ClientError(Exception):
        pass

    exceptions.ClientError = ClientError
    logger = types.ModuleType("pycommon.logger")
    logger.getLogger = lambda _name: Mock()
    decorators = types.ModuleType("pycommon.decorators")
    decorators.required_env_vars = lambda _vars: (lambda fn: fn)
    decorators.track_execution = lambda **_kwargs: (lambda fn: fn)
    resource_perms = types.ModuleType("pycommon.dal.providers.aws.resource_perms")
    resource_perms.DynamoDBOperation = types.SimpleNamespace(PUT_ITEM="put_item")
    stubs = {
        "boto3": boto3,
        "botocore": botocore,
        "botocore.exceptions": exceptions,
        "pycommon": types.ModuleType("pycommon"),
        "pycommon.logger": logger,
        "pycommon.decorators": decorators,
        "pycommon.dal": types.ModuleType("pycommon.dal"),
        "pycommon.dal.providers": types.ModuleType("pycommon.dal.providers"),
        "pycommon.dal.providers.aws": types.ModuleType("pycommon.dal.providers.aws"),
        "pycommon.dal.providers.aws.resource_perms": resource_perms,
    }
    env = {"AMPLIFY_ADMIN_DYNAMODB_TABLE": "admin", "S3_CONSOLIDATION_BUCKET_NAME": "bucket"}
    with patch.dict(sys.modules, stubs), patch.dict(os.environ, env):
        spec = importlib.util.spec_from_file_location("pptx_core_under_test", LAMBDA_ROOT / "powerpoints" / "core.py")
        core = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(core)
    return core, s3, table


def upload_event(file_name, prefix="powerPointTemplates/"):
    # S3 event notifications URL-encode the object key (a space becomes "+").
    return {"Records": [{"s3": {"bucket": {"name": "bucket"}, "object": {"key": quote_plus(prefix + file_name, safe="/")}}}]}


class HandlePptxUploadKeyDecodingTest(unittest.TestCase):
    def run_upload(self, file_name):
        core, s3, table = load_core()
        s3.head_object.return_value = {"Metadata": {}}
        result = core.handle_pptx_upload(upload_event(file_name), None)
        return result, s3, table

    def test_name_with_spaces_is_registered_under_its_real_name(self):
        _, s3, table = self.run_upload("My Template.pptx")
        s3.head_object.assert_called_once_with(Bucket="bucket", Key="powerPointTemplates/My Template.pptx")
        saved = table.put_item.call_args.kwargs["Item"]["data"]
        self.assertEqual([t["name"] for t in saved], ["My Template.pptx"])

    def test_literal_plus_in_name_is_kept(self):
        _, s3, table = self.run_upload("Q3+Q4 plan.pptx")
        s3.head_object.assert_called_once_with(Bucket="bucket", Key="powerPointTemplates/Q3+Q4 plan.pptx")
        self.assertEqual(table.put_item.call_args.kwargs["Item"]["data"][0]["name"], "Q3+Q4 plan.pptx")

    def test_non_ascii_name_is_decoded(self):
        _, s3, table = self.run_upload("Présentation été.pptx")
        s3.head_object.assert_called_once_with(Bucket="bucket", Key="powerPointTemplates/Présentation été.pptx")
        self.assertEqual(table.put_item.call_args.kwargs["Item"]["data"][0]["name"], "Présentation été.pptx")

    def test_plain_name_is_unchanged(self):
        _, s3, table = self.run_upload("Plain.pptx")
        s3.head_object.assert_called_once_with(Bucket="bucket", Key="powerPointTemplates/Plain.pptx")
        self.assertEqual(table.put_item.call_args.kwargs["Item"]["data"][0]["name"], "Plain.pptx")

    def test_other_prefixes_and_empty_keys_are_still_skipped(self):
        core, s3, table = load_core()
        other = upload_event("x.pptx", prefix="somewhere/else/")
        empty = {"Records": [{"s3": {"bucket": {"name": "bucket"}, "object": {}}}]}
        self.assertEqual(core.handle_pptx_upload(other, None), {"status": "done"})
        self.assertEqual(core.handle_pptx_upload(empty, None), {"status": "done"})
        s3.head_object.assert_not_called()
        table.put_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
