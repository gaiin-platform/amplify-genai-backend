"""request_assistant_to_public_ast must support personal Layered Assistants.

Reuses the stubbed core.py loader from test_assistant_tools_persistence.py.
"""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_assistant_tools_persistence import core  # noqa: E402

os.environ.setdefault("ASSISTANTS_DYNAMODB_TABLE", "assistants")
os.environ.setdefault("LAYERED_ASSISTANTS_DYNAMODB_TABLE", "layered")
os.environ.setdefault("OBJECT_ACCESS_DYNAMODB_TABLE", "object-access")


def _client_error(code):
    err = core.ClientError(code)
    err.response = {"Error": {"Code": code}}
    return err


def run_request(assistant_id, layered_item=None, put_error=None):
    layered = mock.MagicMock()
    layered.get_item.return_value = {"Item": layered_item} if layered_item else {}
    object_access = mock.MagicMock()
    if put_error is not None:
        object_access.put_item.side_effect = put_error
    tables = {"layered": layered, "object-access": object_access, "assistants": mock.MagicMock()}
    dynamodb = mock.MagicMock()
    dynamodb.Table.side_effect = lambda name: tables[name]
    with mock.patch.object(core.boto3, "resource", return_value=dynamodb), \
         mock.patch.object(core, "get_most_recent_assistant_version", return_value=None) as regular:
        out = core.request_assistant_to_public_ast(
            {}, None, "TDX-iPaas-150125", "share", {"data": {"assistantId": assistant_id}}
        )
    return out, layered, object_access, regular


class RequestLayeredAssistantAccessTests(unittest.TestCase):
    def test_grants_read_when_available_on_request(self):
        item = {"assistantId": "astr/abc", "data": {"availableOnRequest": True}}
        out, layered, object_access, regular = run_request("astr/abc", item)
        self.assertTrue(out["success"])
        object_access.put_item.assert_called_once_with(
            Item={
                "object_id": "astr/abc",
                "principal_id": "TDX-iPaas-150125",
                "principal_type": "user",
                "object_type": "layered_assistant",
                "permission_level": "read",
                "policy": None,
            },
            ConditionExpression="attribute_not_exists(principal_id)",
        )
        regular.assert_not_called()

    def test_refuses_when_not_available_on_request(self):
        for data in ({}, {"availableOnRequest": False}):
            item = {"assistantId": "astr/abc", "data": data}
            out, _, object_access, _ = run_request("astr/abc", item)
            self.assertFalse(out["success"])
            object_access.put_item.assert_not_called()

    def test_missing_layered_assistant(self):
        out, _, object_access, _ = run_request("astr/nope", None)
        self.assertFalse(out["success"])
        self.assertIn("not found", out["message"])
        object_access.put_item.assert_not_called()

    def test_group_layered_assistants_can_be_requested_too(self):
        item = {"assistantId": "astgr/abc", "data": {"availableOnRequest": True}}
        out, layered, object_access, _ = run_request("astgr/abc", item)
        self.assertTrue(out["success"])
        layered.get_item.assert_called_once_with(Key={"assistantId": "astgr/abc"})
        self.assertEqual(object_access.put_item.call_args.kwargs["Item"]["object_id"], "astgr/abc")

    def test_group_layered_assistant_not_available_is_refused(self):
        out, _, object_access, _ = run_request("astgr/abc", {"data": {}})
        self.assertFalse(out["success"])
        object_access.put_item.assert_not_called()

    def test_existing_grant_is_not_overwritten_and_counts_as_success(self):
        item = {"assistantId": "astr/abc", "data": {"availableOnRequest": True}}
        out, _, object_access, _ = run_request(
            "astr/abc", item, put_error=_client_error("ConditionalCheckFailedException")
        )
        self.assertTrue(out["success"])
        self.assertEqual(
            object_access.put_item.call_args.kwargs["ConditionExpression"],
            "attribute_not_exists(principal_id)",
        )

    def test_other_dynamodb_errors_are_reported_as_failure(self):
        item = {"assistantId": "astr/abc", "data": {"availableOnRequest": True}}
        out, _, _, _ = run_request("astr/abc", item, put_error=_client_error("ProvisionedThroughputExceededException"))
        self.assertFalse(out["success"])

    def test_regular_ids_keep_the_existing_flow(self):
        out, layered, object_access, regular = run_request("ast/1")
        self.assertFalse(out["success"])
        regular.assert_called_once()
        layered.get_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
