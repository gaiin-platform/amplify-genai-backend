"""_has_object_access_grant (embedding/embedding-dual-retrieval.py) honours request-access grants.

The retrieval module has heavy imports and a hyphenated name, so the helper is extracted from the
source and run against fakes.
"""
import ast
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).parents[2] / "embedding" / "embedding-dual-retrieval.py"


def load_helper(query_response=None, raises=False):
    tree = ast.parse(SOURCE.read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_has_object_access_grant")
    module = ast.Module(body=[fn], type_ignores=[])
    table = mock.MagicMock()
    if raises:
        table.query.side_effect = RuntimeError("boom")
    else:
        table.query.return_value = query_response
    boto3 = mock.MagicMock()
    boto3.resource.return_value.Table.return_value = table
    key = mock.MagicMock()
    scope = {
        "boto3": boto3,
        "Key": key,
        "object_access_table": "object-access",
        "permission_levels": ["read", "write", "owner"],
        "logger": mock.MagicMock(),
    }
    exec(compile(module, str(SOURCE), "exec"), scope)
    return scope["_has_object_access_grant"], table


class HasObjectAccessGrantTests(unittest.TestCase):
    def test_read_grant_counts(self):
        helper, _ = load_helper({"Items": [{"permission_level": "read"}]})
        self.assertTrue(helper("astr/abc", "TDX-iPaas-150125"))

    def test_no_row_means_no_access(self):
        helper, _ = load_helper({"Items": []})
        self.assertFalse(helper("astr/abc", "TDX-iPaas-150125"))

    def test_unknown_permission_level_does_not_count(self):
        helper, _ = load_helper({"Items": [{"permission_level": "none"}]})
        self.assertFalse(helper("astr/abc", "TDX-iPaas-150125"))

    def test_errors_deny(self):
        helper, _ = load_helper(raises=True)
        self.assertFalse(helper("astr/abc", "TDX-iPaas-150125"))


if __name__ == "__main__":
    unittest.main()
