import logging
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def ops(monkeypatch):
    base = Path(__file__).resolve().parents[1] / "agent"
    monkeypatch.setitem(sys.modules, "agent.core", SimpleNamespace(
        ActionContext=dict, Action=Mock(), ActionRegistry=Mock()
    ))
    monkeypatch.setitem(sys.modules, "pycommon.logger", SimpleNamespace(getLogger=logging.getLogger))

    def load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    tool = load("agent.components.tool", base / "components" / "tool.py")
    monkeypatch.setitem(sys.modules, "agent.components.tool", tool)
    return load("agent.tools.ops", base / "tools" / "ops.py")


@pytest.mark.parametrize(("kind", "raw", "expected"), [
    ("integer", "10", 10),
    ("number", "-4.25e1", -42.5),
    ("boolean", "false", False),
    ("array", '[1, true, "hello"]', [1, True, "hello"]),
    ("object", '{"active": false}', {"active": False}),
    ("string", "false", "false"),
])
def test_manual_binding_wins_and_is_hidden(ops, monkeypatch, kind, raw, expected):
    schema = {"type": "object", "properties": {"limit": {"type": kind}}, "required": ["limit"]}
    invoke = Mock()
    monkeypatch.setattr(ops, "call_api", invoke)
    spec = {"name": "sampleOp", "id": "sampleOp", "parameters": schema,
            "bindings": {"limit": {"mode": "manual", "value": raw}}}
    tool = ops.op_to_tool(spec)

    assert "limit" not in tool["parameters"]["properties"]
    assert "limit" not in tool["parameters"]["required"]
    assert schema["properties"]["limit"] == {"type": kind}
    assert schema["required"] == ["limit"]
    tool["function"]({}, limit="model-provided")
    invoke.assert_called_once_with(action_context={}, name="sampleOp", payload={"limit": expected})


@pytest.mark.parametrize(("kind", "raw", "error"), [
    ("integer", "", "requires a value"),
    ("string", "  ", "requires a value"),
    ("integer", "4.5", "type integer"),
    ("number", "1e999", "type number"),
    ("boolean", "0", "type boolean"),
    ("array", "[NaN]", "valid JSON"),
    ("object", "[]", "type object"),
])
def test_invalid_manual_binding_fails_before_dispatch(ops, monkeypatch, kind, raw, error):
    invoke = Mock()
    monkeypatch.setattr(ops, "call_api", invoke)
    spec = {"name": "sampleOp", "id": "sampleOp",
            "parameters": {"type": "object", "properties": {"limit": {"type": kind}}},
            "bindings": {"limit": {"mode": "manual", "value": raw}}}
    tool = ops.op_to_tool(spec)
    with pytest.raises(ValueError, match=f"Manual parameter 'limit'.*{error}"):
        tool["function"]({}, limit=1)
    invoke.assert_not_called()
