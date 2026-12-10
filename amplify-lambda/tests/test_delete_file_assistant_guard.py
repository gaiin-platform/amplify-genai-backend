import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

ROOT = Path(__file__).parents[1]

OWNER = "owner@example.edu"
OTHER = "other@example.edu"
KEY = f"{OWNER}/2026-12-01/abc.json"
GLOBAL_KEY = "global/abc.json"

ENV = {
    "FILES_DYNAMO_TABLE": "files",
    "HASH_FILES_DYNAMO_TABLE": "hash-files",
    "ASSISTANTS_DYNAMODB_TABLE": "assistants",
    "OBJECT_ACCESS_DYNAMODB_TABLE": "object-access",
}


def passthrough(*args, **kwargs):
    return lambda fn: fn


def package(name, **attrs):
    module = ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    return module


@pytest.fixture
def files_module():
    """files/file.py with real code and only the project-only imports stubbed."""
    class ClientError(Exception):
        pass

    stubs = {
        "boto3": package("boto3", resource=Mock(return_value=Mock()), client=Mock(return_value=Mock())),
        "boto3.dynamodb": package("boto3.dynamodb"),
        "boto3.dynamodb.types": SimpleNamespace(TypeDeserializer=Mock(), TypeSerializer=Mock()),
        "boto3.dynamodb.conditions": SimpleNamespace(Key=MagicMock()),
        "botocore": package("botocore"),
        "botocore.exceptions": SimpleNamespace(ClientError=ClientError),
        "pycommon": package("pycommon"),
        "pycommon.api": package("pycommon.api"),
        "pycommon.api.ops": SimpleNamespace(api_tool=passthrough),
        "pycommon.authz": SimpleNamespace(validated=passthrough, setup_validated=Mock(), add_api_access_types=passthrough),
        "pycommon.const": SimpleNamespace(APIAccessType=MagicMock(), IMAGE_FILE_TYPES=["image/png"], VIDEO_FILE_TYPES=["video/mp4"]),
        "pycommon.decorators": SimpleNamespace(required_env_vars=passthrough),
        "pycommon.dal": package("pycommon.dal"),
        "pycommon.dal.providers": package("pycommon.dal.providers"),
        "pycommon.dal.providers.aws": package("pycommon.dal.providers.aws"),
        "pycommon.dal.providers.aws.resource_perms": MagicMock(),
        "pycommon.db_utils": SimpleNamespace(convert_floats_to_decimal=lambda value: value),
        "pycommon.logger": SimpleNamespace(getLogger=Mock(return_value=Mock())),
        "pycommon.api.critical_logging": MagicMock(),
        "pycommon.api.data_sources": SimpleNamespace(
            translate_user_data_sources_to_hash_data_sources=Mock(), extract_key=lambda value: value
        ),
        "pycommon.api.object_permissions": SimpleNamespace(can_access_objects=Mock()),
        "pycommon.api.embeddings": SimpleNamespace(delete_embeddings=Mock()),
        "pycommon.api.amplify_groups": SimpleNamespace(verify_member_of_ast_admin_group=Mock()),
        "schemata": package("schemata"),
        "schemata.permissions": SimpleNamespace(get_permission_checker=Mock()),
        "schemata.schema_validation_rules": SimpleNamespace(rules={}),
        "rag": package("rag", limits=Mock(), artifact_cleanup=Mock(), delete_policy=Mock(), retention=Mock()),
        "rag.util": MagicMock(),
        "rag.rag_secrets": SimpleNamespace(store_ds_secrets_for_rag=Mock()),
    }
    with patch.dict(sys.modules, stubs), patch.dict(os.environ, ENV):
        spec = importlib.util.spec_from_file_location("files_file_under_test", ROOT / "files" / "file.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module


class FakeTable:
    def __init__(self, name, access_entries, deleted):
        self.name = name
        self.access_entries = access_entries
        self.deleted = deleted

    def get_item(self, Key):
        if self.name == "files":
            return {"Item": {"id": Key["id"], "type": "text/plain"}}
        if self.name == "hash-files":
            return {"Item": {"id": Key["id"], "textLocationKey": GLOBAL_KEY, "hash": "h"}}
        return {}

    def query(self, **kwargs):
        if self.name == "object-access":
            return {"Items": self.access_entries}
        raise RuntimeError("assistants lookup failed")

    def delete_item(self, Key):
        self.deleted.append((self.name, Key))


def run_delete(module, current_user, access_entries, used_by_assistants):
    """Call the undecorated delete_file. Returns (response, rows deleted from tables, full-deletion calls)."""
    deleted = []
    module.dynamodb = SimpleNamespace(Table=lambda name: FakeTable(name, access_entries, deleted))
    full_deletions = []
    with patch.object(module, "file_used_by_assistants", side_effect=used_by_assistants) as lookup, \
            patch.object(module, "route_full_file_deletion", side_effect=lambda *args: full_deletions.append(args)), \
            patch.object(module, "route_personal_file_deletion", return_value=False):
        response = module.delete_file({}, {}, current_user, "delete_file", {"access_token": "t", "data": {"key": KEY}})
    return response, deleted, full_deletions, lookup


OWNER_ONLY = [{"principal_id": OWNER, "permission_level": "owner"}]


def test_caller_without_access_cannot_remove_the_owners_file_list_entry(files_module):
    response, deleted, full_deletions, lookup = run_delete(
        files_module, OTHER, OWNER_ONLY, lambda owner, key, on_error=False: owner == OWNER
    )

    assert response == {"success": False, "message": "Current user has no access to this file"}
    assert deleted == []
    assert full_deletions == []


def test_owner_keeps_content_while_an_assistant_still_uses_the_file(files_module):
    response, deleted, full_deletions, lookup = run_delete(
        files_module, OWNER, OWNER_ONLY, lambda owner, key, on_error=False: True
    )

    assert response["success"] is True
    assert response["keptForAssistant"] is True
    assert deleted == [("files", {"id": KEY})]
    assert full_deletions == []
    # an unanswerable lookup must keep the content
    assert all(call.kwargs.get("on_error") is True for call in lookup.call_args_list)


def test_owner_deletes_everything_when_no_assistant_uses_the_file(files_module):
    response, deleted, full_deletions, lookup = run_delete(
        files_module, OWNER, OWNER_ONLY, lambda owner, key, on_error=False: False
    )

    assert response == {"success": True, "message": "File deleted successfully"}
    assert len(full_deletions) == 1
    assert "keptForAssistant" not in response


def test_failed_assistant_lookup_keeps_the_content(files_module):
    files_module.dynamodb = SimpleNamespace(Table=lambda name: FakeTable(name, OWNER_ONLY, []))

    assert files_module.file_used_by_assistants(OWNER, KEY, on_error=True) is True
    assert files_module.file_used_by_assistants(OWNER, KEY) is False
