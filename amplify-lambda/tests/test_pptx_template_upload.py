import importlib.util
import json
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
        # Same shape as botocore's: ClientError(error_response, operation_name)
        def __init__(self, error_response=None, operation_name=None):
            super().__init__(str(error_response))
            self.response = error_response or {}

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
    core.time = Mock()  # no real sleeping between conflict retries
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


def client_error(code):
    # Built from the same ClientError the module under test imported.
    return {"Error": {"Code": code, "Message": code}}


class FakeTemplateTable:
    """In-memory stand-in for the single powerPointTemplates item, honoring the conditions the handler uses."""

    def __init__(self, core, item=None):
        self.core = core
        self.item = item
        self.put_calls = []
        self.before_put = None  # callable(table) run after the handler's read, before its write

    def get_item(self, Key, **kwargs):
        return {"Item": json.loads(json.dumps(self.item))} if self.item is not None else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        self.put_calls.append(Item)
        if self.before_put:
            hook, self.before_put = self.before_put, None
            hook(self)
        if ConditionExpression == "attribute_not_exists(config_id)":
            ok = self.item is None
        elif ConditionExpression == "attribute_not_exists(last_updated)":
            ok = self.item is not None and "last_updated" not in self.item
        elif ConditionExpression == "last_updated = :previous":
            ok = self.item is not None and self.item.get("last_updated") == ExpressionAttributeValues[":previous"]
        else:
            ok = ConditionExpression is None
        if not ok:
            raise self.core.ClientError(client_error("ConditionalCheckFailedException"), "PutItem")
        self.item = json.loads(json.dumps(Item))

    def names(self):
        return sorted(t["name"] for t in self.item["data"])


def template(name, available=True, groups=()):
    return {"name": name, "isAvailable": available, "amplifyGroups": list(groups)}


class HandlePptxUploadConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.core, self.s3, _ = load_core()
        self.s3.head_object.return_value = {"Metadata": {}}
        self.table = FakeTemplateTable(self.core)
        self.core.admin_table = self.table

    def upload(self, *names):
        event = {"Records": [upload_event(n)["Records"][0] for n in names]}
        return self.core.handle_pptx_upload(event, None)

    def test_first_template_creates_item_with_unchanged_shape(self):
        self.upload("a.pptx")
        self.assertEqual(set(self.table.item), {"config_id", "data", "last_updated"})
        self.assertEqual(self.table.item["config_id"], "powerPointTemplates")
        self.assertEqual(self.table.item["data"], [template("a.pptx")])

    def test_conflicting_write_is_retried_and_both_templates_are_registered(self):
        self.table.item = {"config_id": "powerPointTemplates", "data": [template("old.pptx")],
                           "last_updated": "2026-01-01T00:00:00+00:00"}

        def other_upload_wins(table):
            # A concurrent invocation registers b.pptx after our read but before our write.
            table.item = {"config_id": "powerPointTemplates",
                          "data": [template("old.pptx"), template("b.pptx")],
                          "last_updated": "2026-01-02T00:00:00+00:00"}

        self.table.before_put = other_upload_wins
        self.upload("a.pptx")
        self.assertEqual(self.table.names(), ["a.pptx", "b.pptx", "old.pptx"])
        self.assertEqual(len(self.table.put_calls), 2)  # one rejected, one retried

    def test_conflict_on_first_ever_write_is_retried(self):
        def other_upload_wins(table):
            table.item = {"config_id": "powerPointTemplates", "data": [template("b.pptx")],
                          "last_updated": "2026-01-02T00:00:00+00:00"}

        self.table.before_put = other_upload_wins
        self.upload("a.pptx")
        self.assertEqual(self.table.names(), ["a.pptx", "b.pptx"])

    def test_legacy_item_without_last_updated_is_updated_conditionally(self):
        self.table.item = {"config_id": "powerPointTemplates", "data": [template("old.pptx")]}
        self.upload("a.pptx")
        self.assertEqual(self.table.names(), ["a.pptx", "old.pptx"])
        self.assertIn("last_updated", self.table.item)

    def test_two_uploads_in_one_event_are_both_registered(self):
        self.upload("a.pptx", "b.pptx")
        self.assertEqual(self.table.names(), ["a.pptx", "b.pptx"])

    def test_unchanged_template_is_not_rewritten(self):
        self.upload("a.pptx")
        self.table.put_calls.clear()
        self.upload("a.pptx")
        self.assertEqual(self.table.put_calls, [])

    def test_changed_metadata_updates_existing_entry(self):
        self.upload("a.pptx")
        self.s3.head_object.return_value = {"Metadata": {"isavailable": "false", "amplifygroups": "g1,g2"}}
        self.upload("a.pptx")
        self.assertEqual(self.table.item["data"], [template("a.pptx", False, ["g1", "g2"])])

    def test_gives_up_with_an_error_when_the_conflict_never_clears(self):
        self.table.item = {"config_id": "powerPointTemplates", "data": [], "last_updated": "t0"}
        counter = {"n": 0}
        original_put = self.table.put_item

        def always_conflicting(Item, **kwargs):
            counter["n"] += 1
            self.table.item = {"config_id": "powerPointTemplates", "data": [],
                               "last_updated": f"t{counter['n']}"}
            return original_put(Item, **kwargs)

        self.table.put_item = always_conflicting
        with self.assertRaises(RuntimeError):
            self.upload("a.pptx")
        self.assertEqual(counter["n"], self.core.MAX_REGISTER_ATTEMPTS)


class HandlePptxUploadFailureTest(unittest.TestCase):
    def setUp(self):
        self.core, self.s3, self.table = load_core()
        self.s3.head_object.return_value = {"Metadata": {}}

    def test_read_error_raises_and_does_not_overwrite_the_list(self):
        self.table.get_item.side_effect = self.core.ClientError(client_error("ProvisionedThroughputExceededException"), "GetItem")
        with self.assertRaises(RuntimeError):
            self.core.handle_pptx_upload(upload_event("a.pptx"), None)
        self.table.put_item.assert_not_called()

    def test_write_error_other_than_a_conflict_is_raised(self):
        self.table.put_item.side_effect = self.core.ClientError(client_error("AccessDeniedException"), "PutItem")
        with self.assertRaises(RuntimeError):
            self.core.handle_pptx_upload(upload_event("a.pptx"), None)
        self.assertEqual(self.table.put_item.call_count, 1)  # not retried as if it were a conflict

    def test_head_object_error_other_than_not_found_is_raised(self):
        self.s3.head_object.side_effect = self.core.ClientError(client_error("503"), "HeadObject")
        with self.assertRaises(RuntimeError):
            self.core.handle_pptx_upload(upload_event("a.pptx"), None)
        self.table.put_item.assert_not_called()

    def test_object_that_no_longer_exists_is_skipped_without_failing_the_event(self):
        self.s3.head_object.side_effect = self.core.ClientError(client_error("404"), "HeadObject")
        self.assertEqual(self.core.handle_pptx_upload(upload_event("a.pptx"), None), {"status": "done"})
        self.table.put_item.assert_not_called()

    def test_one_failing_record_does_not_stop_the_others(self):
        core, s3, _ = load_core()
        table = FakeTemplateTable(core)
        core.admin_table = table
        s3.head_object.side_effect = [core.ClientError(client_error("500"), "HeadObject"), {"Metadata": {}}]
        event = {"Records": [upload_event("bad.pptx")["Records"][0], upload_event("good.pptx")["Records"][0]]}
        with self.assertRaises(RuntimeError) as ctx:
            core.handle_pptx_upload(event, None)
        self.assertIn("bad.pptx", str(ctx.exception))
        self.assertEqual(table.names(), ["good.pptx"])


if __name__ == "__main__":
    unittest.main()
