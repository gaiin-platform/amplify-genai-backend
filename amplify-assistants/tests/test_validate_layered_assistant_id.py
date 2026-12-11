"""validate_assistant_id must recognize Layered Assistant IDs (issue #488).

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


def run_validate(assistant_id, layered_item=None, regular_found=True):
    layered = mock.MagicMock()
    layered.get_item.return_value = {"Item": layered_item} if layered_item else {}
    assistants = mock.MagicMock()
    tables = {"layered": layered, "assistants": assistants}
    dynamodb = mock.MagicMock()
    dynamodb.Table.side_effect = lambda name: tables[name]
    found = {"id": assistant_id} if regular_found else None
    with mock.patch.object(core.boto3, "resource", return_value=dynamodb), \
         mock.patch.object(core, "get_most_recent_assistant_version", return_value=found) as regular:
        out = core.validate_assistant_id({}, None, "u@x.edu", "validate", {"data": {"assistantId": assistant_id}})
    return out, layered, regular


class ValidateLayeredAssistantIdTests(unittest.TestCase):
    def test_layered_ids_found_in_layered_table(self):
        for aid in ("astr/abc", "astgr/abc"):
            out, layered, regular = run_validate(aid, layered_item={"assistantId": aid})
            self.assertTrue(out["success"], aid)
            layered.get_item.assert_called_once_with(Key={"assistantId": aid})
            regular.assert_not_called()

    def test_layered_id_missing_is_not_valid(self):
        out, _, regular = run_validate("astr/nope", layered_item=None)
        self.assertFalse(out["success"])
        regular.assert_not_called()

    def test_regular_id_never_touches_layered_table(self):
        out, layered, regular = run_validate("ast/1")
        self.assertTrue(out["success"])
        layered.get_item.assert_not_called()
        regular.assert_called_once()

    def test_regular_id_missing_still_invalid(self):
        out, layered, _ = run_validate("ast/1", regular_found=False)
        self.assertFalse(out["success"])
        layered.get_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
