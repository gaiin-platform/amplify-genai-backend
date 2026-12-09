"""Tests for granting file access to the people an assistant is shared with.

Reuses the stubbed core.py loader from test_assistant_tools_persistence.py, so this runs
with plain `python -m unittest`.
"""
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
from test_assistant_tools_persistence import core  # noqa: E402

os.environ.setdefault("OBJECT_ACCESS_DYNAMODB_TABLE", "object-access")
os.environ.setdefault("ASSISTANT_LOOKUP_DYNAMODB_TABLE", "assistant-lookup")


def conditional_check_failed():
    error = core.ClientError("conditional check failed")
    error.response = {"Error": {"Code": "ConditionalCheckFailedException"}}
    return error


class FakeObjectAccessTable:
    """get_item / put_item (with attribute_not_exists) / paged query over (object_id, principal_id)."""

    def __init__(self, records=(), pages=None):
        self.records = {(r["object_id"], r["principal_id"]): r for r in records}
        self.pages = pages

    def get_item(self, Key):
        record = self.records.get((Key["object_id"], Key["principal_id"]))
        return {"Item": record} if record else {}

    def put_item(self, Item, ConditionExpression=None):
        key = (Item["object_id"], Item["principal_id"])
        if ConditionExpression and key in self.records:
            raise conditional_check_failed()
        self.records[key] = Item

    def query(self, **kwargs):
        start = kwargs.get("ExclusiveStartKey", 0)
        page = {"Items": self.pages[start]}
        if start + 1 < len(self.pages):
            page["LastEvaluatedKey"] = start + 1
        return page


class FakeLookupTable:
    def __init__(self, items):
        self.items = items
        self.queries = 0

    def query(self, **_kwargs):
        self.queries += 1
        return {"Items": self.items}


def record(object_id, principal_id, level="read", principal_type="user"):
    return {
        "object_id": object_id,
        "principal_id": principal_id,
        "principal_type": principal_type,
        "permission_level": level,
    }


def patch_tables(object_access, lookup=None):
    tables = {"object-access": object_access, "assistant-lookup": lookup}
    resource = mock.MagicMock()
    resource.Table.side_effect = lambda name: tables[name]
    return mock.patch.object(core.boto3, "resource", return_value=resource)


class GrantFileReadAccessTests(unittest.TestCase):
    def grant(self, records, grantor, users, keys):
        table = FakeObjectAccessTable(records)
        with patch_tables(table):
            core.grant_file_read_access(grantor, users, keys)
        return table.records

    def test_owner_grants_read(self):
        records = self.grant([record("f1", "owner@x.edu", "owner")], "owner@x.edu", ["bob@x.edu"], ["f1"])
        granted = records[("f1", "bob@x.edu")]
        self.assertEqual(granted["permission_level"], "read")
        self.assertEqual(granted["object_type"], "datasource")
        self.assertEqual(granted["principal_type"], "user")

    def test_writer_can_grant(self):
        records = self.grant([record("f1", "w@x.edu", "write")], "w@x.edu", ["bob@x.edu"], ["f1"])
        self.assertIn(("f1", "bob@x.edu"), records)

    def test_reader_cannot_pass_a_file_on(self):
        records = self.grant([record("f1", "r@x.edu", "read")], "r@x.edu", ["bob@x.edu"], ["f1"])
        self.assertNotIn(("f1", "bob@x.edu"), records)

    def test_grantor_without_a_record_grants_nothing(self):
        records = self.grant([], "owner@x.edu", ["bob@x.edu"], ["f1"])
        self.assertEqual(records, {})

    def test_existing_higher_permission_is_not_downgraded(self):
        records = self.grant(
            [record("f1", "owner@x.edu", "owner"), record("f1", "bob@x.edu", "write")],
            "owner@x.edu", ["bob@x.edu"], ["f1"],
        )
        self.assertEqual(records[("f1", "bob@x.edu")]["permission_level"], "write")

    def test_one_unshareable_file_does_not_stop_the_others(self):
        records = self.grant(
            [record("f1", "owner@x.edu", "read"), record("f2", "owner@x.edu", "owner")],
            "owner@x.edu", ["bob@x.edu"], ["f1", "f2"],
        )
        self.assertNotIn(("f1", "bob@x.edu"), records)
        self.assertIn(("f2", "bob@x.edu"), records)

    def test_grantor_and_duplicate_users_are_ignored(self):
        records = self.grant(
            [record("f1", "owner@x.edu", "owner")],
            "owner@x.edu", ["owner@x.edu", "bob@x.edu", "bob@x.edu", ""], ["f1"],
        )
        self.assertEqual(set(records), {("f1", "owner@x.edu"), ("f1", "bob@x.edu")})
        self.assertEqual(records[("f1", "owner@x.edu")]["permission_level"], "owner")


class AssistantFileKeysTests(unittest.TestCase):
    def keys(self, entry, drive_sources=()):
        drive_module = types.ModuleType("service.drive_datasources")
        drive_module.extract_drive_datasources = lambda _data: list(drive_sources)
        modules = {"service": types.ModuleType("service"), "service.drive_datasources": drive_module}
        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(core, "get_data_source_keys", side_effect=lambda sources: [s["id"] for s in sources]):
            return core.assistant_file_keys(entry)

    def test_only_real_files_are_returned(self):
        entry = {
            "dataSources": [
                {"id": "global/a", "type": "text/plain"},
                {"id": "global/a", "type": "text/plain"},
                {"id": "tag://team"},
                {"id": "bedrock-kb://kb"},
                {"id": "https://example.com", "type": "website/url"},
                {"id": "global/site", "type": "website/sitemap"},
                {"id": ""},
            ],
            "data": {},
        }
        self.assertEqual(self.keys(entry), ["global/a"])

    def test_drive_files_are_included(self):
        entry = {"dataSources": [{"id": "global/a", "type": "text/plain"}], "data": {"integrationDriveData": {"x": 1}}}
        drive = [{"id": "global/drive", "type": "application/pdf"}]
        self.assertEqual(self.keys(entry, drive), ["global/a", "global/drive"])

    def test_no_files_returns_empty(self):
        self.assertEqual(self.keys({"dataSources": [], "data": {}}), [])
        self.assertEqual(self.keys(None), [])


class AssistantRecipientsTests(unittest.TestCase):
    ENTRY = {"assistantId": "astp/1", "user": "owner@x.edu"}

    def recipients(self, pages, lookup_items, **kwargs):
        table = FakeObjectAccessTable(pages=pages)
        lookup = FakeLookupTable(lookup_items)
        with patch_tables(table, lookup):
            return core.assistant_recipients(self.ENTRY, **kwargs), lookup

    def test_share_button_users_across_pages_excluding_owner_and_groups(self):
        pages = [
            [record("astp/1", "owner@x.edu", "owner"), record("astp/1", "a@x.edu")],
            [record("astp/1", "b@x.edu"), record("astp/1", "team", principal_type="group")],
        ]
        users, _ = self.recipients(pages, [])
        self.assertEqual(users, ["a@x.edu", "b@x.edu"])

    def test_specific_people_are_included_but_public_paths_are_not(self):
        lookup_items = [
            {"public": False, "accessTo": {"users": ["c@x.edu", "owner@x.edu"]}},
            {"public": True, "accessTo": {"users": ["d@x.edu"]}},
        ]
        users, _ = self.recipients([[record("astp/1", "a@x.edu")]], lookup_items)
        self.assertEqual(users, ["a@x.edu", "c@x.edu"])

    def test_path_users_can_be_left_out(self):
        lookup_items = [{"public": False, "accessTo": {"users": ["c@x.edu"]}}]
        users, lookup = self.recipients([[record("astp/1", "a@x.edu")]], lookup_items, include_path_users=False)
        self.assertEqual(users, ["a@x.edu"])
        self.assertEqual(lookup.queries, 0)


if __name__ == "__main__":
    unittest.main()
