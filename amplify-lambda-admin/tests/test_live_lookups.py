"""The two live look-ups (SNS subscription, SSM web search key) are second-pass only: the fast load returns the saved
rows untouched, and the slow load adds the live parts under their own keys."""
import os
import sys
from pathlib import Path
from unittest import mock

import pytest
from botocore.exceptions import ClientError

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT))
for name in ("AMPLIFY_ADMIN_DYNAMODB_TABLE", "AMPLIFY_ADMIN_LOGS_DYNAMODB_TABLE", "APP_ARN_NAME", "SECRETS_ARN_NAME",
             "LLM_ENDPOINTS_SECRETS_NAME", "API_BASE_URL"):
    os.environ.setdefault(name, "x")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

with mock.patch("boto3.resource"), mock.patch("boto3.client"):
    import service.core as core  # noqa: E402


def handler():
    """The undecorated get_configs: walk the decorators' closures until the function itself is found."""
    seen, queue = set(), [core.get_configs]
    while queue:
        fn = queue.pop()
        if getattr(fn, "__name__", "") == "get_configs" and "current_user" in fn.__code__.co_varnames[:5]:
            return fn
        for cell in (fn.__closure__ or ()):
            inner = cell.cell_contents
            if callable(inner) and id(inner) not in seen:
                seen.add(id(inner))
                queue.append(inner)
    raise AssertionError("get_configs not found")


class Dynamo:
    def __init__(self, rows):
        self.rows = rows

    def batch_get_item(self, RequestItems):
        table = next(iter(RequestItems))
        return {"Responses": {table: [{"config_id": k, "data": v} for k, v in self.rows.items()]}}


class Table:
    name = "admin"

    def __init__(self, rows):
        self.rows = rows

    def put_item(self, Item):   # missing base feature flags are written back on read
        pass

    def get_item(self, Key):
        key = Key["config_id"]
        return {"Item": {"config_id": key, "data": self.rows[key]}} if key in self.rows else {}


@pytest.fixture
def stack(monkeypatch):
    rows = {
        "admins": ["boss@x.edu"],
        "criticalErrors": {"isActive": True, "email": "ops@x.edu"},
        "webSearchConfig": {"provider": "tavily"},
    }
    monkeypatch.setattr(core, "dynamodb", Dynamo(rows))
    monkeypatch.setattr(core, "admin_table", Table(rows))
    calls = []
    monkeypatch.setattr(core, "get_sns_subscription_status", lambda e, t: calls.append("sns") or {"status": "confirmed", "message": "ok"})
    monkeypatch.setattr(core, "initialize_config", lambda config_type: {})   # rows that were never saved
    monkeypatch.setattr(core, "authorized_admin", lambda user: user == "boss@x.edu")
    monkeypatch.setenv("CRITICAL_ERRORS_SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:1:topic")
    ssm = mock.Mock()
    ssm.get_parameter.side_effect = lambda **kw: calls.append("ssm") or {"Parameter": {"Value": "sk-abcdefghijkl"}}
    monkeypatch.setattr(core, "ssm_read_client", ssm)
    monkeypatch.setattr(core, "get_secret", lambda n, r: {"s": n})
    monkeypatch.setattr(core, "get_supported_models", lambda t: {"success": True, "data": {}})
    monkeypatch.setattr(core, "get_all_ast_admin_groups", lambda t: {"success": True, "data": []})
    monkeypatch.setattr(core, "get_all_op", lambda t: {"success": True, "data": []})
    return calls, rows


def call(lazy, user="boss@x.edu"):
    return handler()({"queryStringParameters": {"lazy_load": lazy}}, None, user, "n", {"access_token": "t"})


def test_fast_load_returns_the_saved_rows_without_any_live_lookup(stack):
    calls, _ = stack
    data = call("1")["data"]
    assert calls == []
    assert data["criticalErrors"] == {"isActive": True, "email": "ops@x.edu"}
    assert data["webSearchConfig"] == {"provider": "tavily"}


def test_slow_load_adds_the_live_parts_under_their_own_keys(stack):
    calls, _ = stack
    data = call("0")["data"]
    assert sorted(calls) == ["sns", "ssm"]
    assert data["criticalErrorsStatus"] == {"status": "confirmed", "message": "ok"}
    assert data["webSearchKey"] == {"isEnabled": True, "maskedKey": core.mask_api_key("sk-abcdefghijkl")}


def test_slow_load_includes_ops_and_openai_endpoints(stack, monkeypatch):
    """The classic admin UI saves back whatever list it was given, so these must be the real stored values."""
    called = []
    monkeypatch.setattr(core, "get_all_op", lambda t: called.append("ops") or {"success": True, "data": [{"name": "op1"}]})
    monkeypatch.setattr(core, "get_secret", lambda n, r: called.append(n) or {"s": n})
    monkeypatch.setattr(core, "secret_name_map", {**core.secret_name_map, core.AdminConfigTypes.OPENAI_ENDPOINTS: "openai-secret"})
    data = call("0")["data"]
    assert data["openaiEndpoints"] == {"s": "openai-secret"}
    assert data["ops"] == [{"name": "op1"}]
    assert "ops" in called and "openai-secret" in called
    assert {"applicationVariables", "applicationSecrets", "supportedModels", "assistantAdminGroups"} <= set(data)


def test_slow_load_does_not_read_endpoints_or_ops_for_a_non_admin(stack, monkeypatch):
    called = []
    monkeypatch.setattr(core, "get_secret", lambda n, r: called.append(n) or {"s": n})
    monkeypatch.setattr(core, "secret_name_map", {**core.secret_name_map, core.AdminConfigTypes.OPENAI_ENDPOINTS: "openai-secret"})
    assert call("0", user="evil@x.edu")["success"] is False
    assert "openai-secret" not in called


def test_slow_load_never_runs_the_lookups_for_a_non_admin(stack):
    calls, _ = stack
    assert call("0", user="evil@x.edu") == {"success": False, "message": "User is not an authorized admin"}
    assert calls == []


def test_inactive_notifications_report_not_subscribed_without_calling_sns(stack):
    calls, rows = stack
    rows["criticalErrors"] = {"isActive": False, "email": ""}
    assert call("0")["data"]["criticalErrorsStatus"]["status"] == "not_subscribed"
    assert "sns" not in calls


def test_no_provider_means_no_ssm_call_and_an_empty_result(stack):
    calls, rows = stack
    rows["webSearchConfig"] = None
    assert call("0")["data"]["webSearchKey"] == {}
    assert "ssm" not in calls


def test_a_missing_secret_is_reported_as_unconfigured(stack, monkeypatch):
    missing = ClientError({"Error": {"Code": "ParameterNotFound"}}, "GetParameter")
    core.ssm_read_client.get_parameter.side_effect = missing
    assert call("0")["data"]["webSearchKey"] == {"maskedKey": None, "isEnabled": False}


def test_a_failing_lookup_does_not_break_the_rest_of_the_load(stack, monkeypatch):
    monkeypatch.setattr(core, "get_sns_subscription_status", lambda e, t: (_ for _ in ()).throw(RuntimeError("sns down")))
    data = call("0")["data"]
    assert data["criticalErrorsStatus"]["status"] == "error"
    assert data["webSearchKey"]["isEnabled"] is True

