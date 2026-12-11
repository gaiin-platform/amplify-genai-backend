"""
Tests for the reasoning_effort handling when tools are sent (agent/prompt.py).

OpenAI rejects function tools on /v1/chat/completions when reasoning_effort is not
'none' for reasoning-tier models such as gpt-5.5. The agent loop always sends tools,
so generate_response must send reasoning_effort='none' for models whose litellm
metadata accepts it, and must leave models that do not accept it (o-series, gpt-5)
untouched. litellm, boto3 and pycommon are stubbed; no network or AWS access is needed.

Run from the amplify-agent-loop-lambda directory:
    python -m pytest tests/test_tools_reasoning_effort.py -q
"""
import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("attr")

AGENT_DIR = Path(__file__).resolve().parents[1] / "agent"

# Subset of litellm's model map (same keys/flags as litellm 1.100.4).
MODEL_COST = {
    "gpt-5.5": {"supports_reasoning": True, "supports_none_reasoning_effort": True},
    "gpt-5.2": {
        "supports_reasoning": True,
        "supports_none_reasoning_effort": True,
        "default_reasoning_effort": "none",
    },
    "gpt-5.4-pro": {"supports_reasoning": True, "supports_none_reasoning_effort": False},
    "gpt-5": {"supports_reasoning": True, "supports_none_reasoning_effort": False},
    "gpt-5-mini": {"supports_reasoning": True, "supports_none_reasoning_effort": False},
    "o3": {"supports_reasoning": True, "supports_none_reasoning_effort": False},
    "o4-mini": {"supports_reasoning": True},
    "gpt-4o": {"supports_function_calling": True},
}

TOOLS = [{"type": "function", "function": {"name": "do_it", "parameters": {"type": "object"}}}]


def _stub(monkeypatch, name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def env(monkeypatch):
    completion = MagicMock(name="completion")
    _stub(monkeypatch, "litellm", completion=completion, model_cost=MODEL_COST)
    _stub(monkeypatch, "boto3")
    _stub(monkeypatch, "pycommon")
    _stub(monkeypatch, "pycommon.api")
    _stub(monkeypatch, "pycommon.api.accounting", record_usage=lambda *a, **k: 0.0)
    _stub(monkeypatch, "pycommon.api.secrets", get_secret_value=lambda *a, **k: "{}")
    _stub(monkeypatch, "pycommon.authz", is_rate_limited=lambda *a, **k: (False, ""))
    _stub(monkeypatch, "pycommon.logger", getLogger=logging.getLogger)
    _stub(
        monkeypatch,
        "pycommon.api.critical_logging",
        log_critical_error=MagicMock(),
        SEVERITY_HIGH="HIGH",
    )

    spec = importlib.util.spec_from_file_location("agent_prompt_under_test", AGENT_DIR / "prompt.py")
    prompt_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prompt_module)
    return SimpleNamespace(prompt=prompt_module, completion=completion)


def _response():
    message = SimpleNamespace(content="ok", tool_calls=None)
    return SimpleNamespace(
        id="resp-1",
        choices=[SimpleNamespace(message=message)],
        get=lambda key, default=None: default,
    )


def _completion_kwargs(env, model, tools):
    env.completion.return_value = _response()
    prompt = env.prompt.Prompt(messages=[{"role": "user", "content": "hi"}], tools=tools)
    env.prompt.generate_response(model, prompt, {"user": "u"}, {})
    assert env.completion.call_count == 1
    return env.completion.call_args.kwargs


@pytest.mark.parametrize("model", ["openai/gpt-5.5", "openai/gpt-5.2"])
def test_none_accepting_openai_model_with_tools_sends_reasoning_effort_none(env, model):
    kwargs = _completion_kwargs(env, model, TOOLS)

    assert kwargs["reasoning_effort"] == "none"
    assert kwargs["tools"] == TOOLS
    assert kwargs["allowed_openai_params"] == ["tools"]
    assert kwargs["max_completion_tokens"] == 4096


@pytest.mark.parametrize(
    "model",
    [
        "openai/o3",  # accepts tools on chat completions, rejects 'none'
        "openai/o4-mini",
        "openai/gpt-5",
        "openai/gpt-5-mini",
        "openai/gpt-5.4-pro",
        "openai/gpt-4o",
        "openai/gpt-9.9-not-in-litellm-map",
        "azure/gpt-5.5",  # only direct OpenAI is covered
        "bedrock/us.openai.gpt-5.6-luna",
        "bedrock/us.anthropic.claude-haiku-4-5",
        "gemini/gemini-2.5-pro",
    ],
)
def test_other_models_with_tools_are_left_untouched(env, model):
    kwargs = _completion_kwargs(env, model, TOOLS)

    assert "reasoning_effort" not in kwargs
    assert kwargs["tools"] == TOOLS


def test_calls_without_tools_are_left_untouched(env):
    kwargs = _completion_kwargs(env, "openai/gpt-5.5", [])

    assert "reasoning_effort" not in kwargs
    assert "tools" not in kwargs


@pytest.mark.parametrize("model", [None, "", "gpt-5.5", "openai/"])
def test_tools_reasoning_params_tolerates_odd_model_strings(env, model):
    assert env.prompt.tools_reasoning_params(model) == {}
