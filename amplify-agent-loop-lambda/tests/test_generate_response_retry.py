"""
Tests for generate_response retry and best-effort handling (agent/prompt.py).

litellm, boto3 and pycommon are stubbed, so no network or AWS access is needed.
Run from the amplify-agent-loop-lambda directory:
    python -m pytest tests/test_generate_response_retry.py -q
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


# --- fake litellm exception hierarchy (mirrors the real class relationships) ---
class APIError(Exception):
    status_code = None


class ServiceUnavailableError(APIError):
    status_code = 503


class Timeout(APIError):
    status_code = 408


class RateLimitError(APIError):
    status_code = 429


class BadRequestError(APIError):
    status_code = 400


class AuthenticationError(APIError):
    status_code = 401


class ContextWindowExceededError(BadRequestError):
    pass


def _stub(monkeypatch, name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def env(monkeypatch):
    completion = MagicMock(name="completion")
    log_critical_error = MagicMock(name="log_critical_error")

    _stub(
        monkeypatch,
        "litellm",
        completion=completion,
        ServiceUnavailableError=ServiceUnavailableError,
        Timeout=Timeout,
        RateLimitError=RateLimitError,
        BadRequestError=BadRequestError,
        AuthenticationError=AuthenticationError,
    )
    _stub(monkeypatch, "boto3")
    _stub(monkeypatch, "pycommon")
    _stub(monkeypatch, "pycommon.api")
    _stub(monkeypatch, "pycommon.api.accounting", record_usage=lambda *a, **k: 0.25)
    _stub(monkeypatch, "pycommon.api.secrets", get_secret_value=lambda *a, **k: "{}")
    _stub(monkeypatch, "pycommon.authz", is_rate_limited=lambda *a, **k: (False, ""))
    _stub(monkeypatch, "pycommon.logger", getLogger=logging.getLogger)
    _stub(
        monkeypatch,
        "pycommon.api.critical_logging",
        log_critical_error=log_critical_error,
        SEVERITY_HIGH="HIGH",
    )

    spec = importlib.util.spec_from_file_location("agent_prompt_under_test", AGENT_DIR / "prompt.py")
    prompt_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(prompt_module)

    sleeps = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    return SimpleNamespace(
        prompt=prompt_module, completion=completion, critical=log_critical_error, sleeps=sleeps
    )


def _ok_response(text="hello"):
    message = SimpleNamespace(content=text, tool_calls=None)
    return SimpleNamespace(
        id="resp-1",
        choices=[SimpleNamespace(message=message)],
        get=lambda key, default=None: {"usage": {"prompt_tokens": 3, "completion_tokens": 2}}.get(
            key, default
        ),
    )


def _call(env, best_effort=False, tools=None, **prompt_kwargs):
    prompt = env.prompt.Prompt(
        messages=[{"role": "user", "content": "hi"}], tools=tools or [], **prompt_kwargs
    )
    kwargs = {"best_effort": True} if best_effort else {}
    return env.prompt.generate_response("bedrock/some-model", prompt, {"user": "u"}, {}, **kwargs)


def test_transient_error_is_retried_then_succeeds(env):
    env.completion.side_effect = [ServiceUnavailableError("503"), _ok_response("recovered")]

    result, cost = _call(env)

    assert result == "recovered"
    assert cost == 0.25
    assert env.completion.call_count == 2
    assert len(env.sleeps) == 1
    assert 0 < env.sleeps[0] <= 5
    env.critical.assert_not_called()


def test_retry_is_bounded_and_failure_is_still_critical(env):
    env.completion.side_effect = ServiceUnavailableError("503")

    with pytest.raises(ServiceUnavailableError):
        _call(env)

    assert env.completion.call_count == 3
    assert len(env.sleeps) == 2
    env.critical.assert_called_once()
    assert env.critical.call_args.kwargs["severity"] == "HIGH"


@pytest.mark.parametrize("error", [Timeout("t"), RateLimitError("429")])
def test_other_transient_classes_are_retried(env, error):
    env.completion.side_effect = [error, _ok_response()]
    _call(env)
    assert env.completion.call_count == 2


def test_generic_5xx_status_is_retried(env):
    class UpstreamError(Exception):
        status_code = 502

    env.completion.side_effect = [UpstreamError("bad gateway"), _ok_response()]
    _call(env)
    assert env.completion.call_count == 2


@pytest.mark.parametrize(
    "error",
    [
        BadRequestError("bad"),
        AuthenticationError("auth"),
        ContextWindowExceededError("too long"),
        ValueError("boom"),
    ],
)
def test_deterministic_errors_are_not_retried(env, error):
    env.completion.side_effect = error

    with pytest.raises(type(error)):
        _call(env)

    assert env.completion.call_count == 1
    assert env.sleeps == []
    env.critical.assert_called_once()


def test_retry_applies_to_tool_calls_too(env):
    env.completion.side_effect = [Timeout("t"), _ok_response("with tools")]
    result, _ = _call(env, tools=[{"type": "function", "function": {"name": "x"}}])
    assert result == "with tools"
    assert env.completion.call_count == 2


def test_best_effort_failure_does_not_log_critical_error(env):
    env.completion.side_effect = ServiceUnavailableError("503")

    with pytest.raises(ServiceUnavailableError):
        _call(env, best_effort=True)

    # Still retried, still re-raised so the caller can fall back, but no HIGH page.
    assert env.completion.call_count == 3
    env.critical.assert_not_called()


def test_create_llm_forwards_best_effort_from_prompt_metadata(env, monkeypatch):
    seen = []

    def fake_generate_response(model, prompt, account_details, details, best_effort=False):
        seen.append(best_effort)
        return "ok", 0.0

    monkeypatch.setattr(env.prompt, "litellm_model_str", lambda m: f"bedrock/{m}")
    monkeypatch.setattr(env.prompt, "generate_response", fake_generate_response)
    llm = env.prompt.create_llm("token", "some-model")

    llm(env.prompt.Prompt(messages=[]))
    llm(env.prompt.Prompt(messages=[], metadata={"best_effort": True}))

    assert seen == [False, True]


def test_filter_tools_by_relevance_marks_its_prompt_best_effort(env, monkeypatch):
    class ActionRegistry:
        def __init__(self):
            self.actions = {}

    tool_module = ModuleType("agent.components.tool")
    tool_module.tools = {}
    _stub(monkeypatch, "agent")
    _stub(monkeypatch, "agent.components")
    monkeypatch.setitem(sys.modules, "agent.components.tool", tool_module)
    sys.modules["agent.components"].tool = tool_module
    _stub(monkeypatch, "agent.core", Action=object, ActionRegistry=ActionRegistry)
    _stub(monkeypatch, "agent.prompt", Prompt=env.prompt.Prompt)

    spec = importlib.util.spec_from_file_location(
        "registry_under_test", AGENT_DIR / "components" / "python_action_registry.py"
    )
    registry_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(registry_module)

    registry = registry_module.PythonActionRegistry()
    registry.actions = {
        name: SimpleNamespace(parameters={}, description=name) for name in ("a", "b")
    }
    prompts = []

    def failing_llm(prompt):
        prompts.append(prompt)
        raise ServiceUnavailableError("503")

    result = registry.filter_tools_by_relevance(failing_llm, "do something")

    assert result is registry
    assert set(registry.actions) == {"a", "b"}  # failure keeps all tools
    assert prompts[0].metadata == {"best_effort": True}
