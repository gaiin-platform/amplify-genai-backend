import os
import sys
import unittest
from unittest import mock

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from botocore.exceptions import ClientError  # noqa: E402

from utilities import runtime_config_manager as rcm  # noqa: E402


def client_error(code="TooManyRequestsException", op="GetResources"):
    return ClientError({"Error": {"Code": code, "Message": "Too Many Requests"}}, op)


def make_paginator(pages_or_errors):
    """Paginator whose paginate() yields pages, or raises when given an Exception."""
    paginator = mock.Mock()
    calls = iter(pages_or_errors)

    def paginate(**kwargs):
        paginator.last_kwargs = kwargs
        item = next(calls)
        if isinstance(item, Exception):
            raise item
        return iter(item)

    paginator.paginate.side_effect = paginate
    return paginator


PAGE = [{"items": [
    {"id": "r1", "path": "/"},
    {"id": "r2", "path": "/chat"},
    {"id": "r3", "path": "/assistant-api/execute-custom-auto"},
]}]


class ListResourcePathsTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(rcm, "apigateway")
        self.apigw = patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch.object(rcm.time, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_lists_with_max_page_size_and_builds_path_map(self):
        paginator = make_paginator([PAGE])
        self.apigw.get_paginator.return_value = paginator

        result = rcm.list_resource_paths("api")

        self.assertEqual(result["/chat"], "r2")
        self.assertEqual(paginator.last_kwargs["restApiId"], "api")
        self.assertEqual(paginator.last_kwargs["PaginationConfig"], {"PageSize": 500})
        self.sleep.assert_not_called()

    def test_retries_throttle_then_succeeds(self):
        self.apigw.get_paginator.return_value = make_paginator(
            [client_error(), client_error(), PAGE]
        )

        result = rcm.list_resource_paths("api")

        self.assertEqual(result["/chat"], "r2")
        self.assertEqual(self.sleep.call_count, 2)

    def test_raises_distinct_error_after_max_throttles(self):
        self.apigw.get_paginator.return_value = make_paginator(
            [client_error() for _ in range(rcm.THROTTLE_MAX_ATTEMPTS)]
        )

        with self.assertRaises(rcm.ApiGatewayThrottledError) as ctx:
            rcm.list_resource_paths("api")

        self.assertIn("throttled", str(ctx.exception))
        self.assertEqual(self.sleep.call_count, rcm.THROTTLE_MAX_ATTEMPTS - 1)

    def test_non_throttle_error_is_not_retried(self):
        self.apigw.get_paginator.return_value = make_paginator(
            [client_error("NotFoundException")]
        )

        with self.assertRaises(ClientError):
            rcm.list_resource_paths("api")

        self.sleep.assert_not_called()


class ResourceLookupTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(rcm, "list_resource_paths", return_value={
            "/chat": "r2",
            "/a": "r3",
        })
        self.list_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def test_index_lists_api_once_for_many_lookups(self):
        index = rcm.ResourceIndex("api")

        self.assertEqual(rcm.find_resource_by_path("api", "/chat", index), "r2")
        self.assertEqual(rcm.find_resource_by_path("api", "a", index), "r3")  # no leading slash
        self.assertIsNone(rcm.find_resource_by_path("api", "/missing", index))

        self.assertEqual(self.list_mock.call_count, 1)

    def test_missing_path_returns_none(self):
        self.assertIsNone(rcm.find_resource_by_path("api", "/missing"))

    def test_listing_failure_is_raised_not_reported_as_not_found(self):
        self.list_mock.side_effect = rcm.ApiGatewayThrottledError("throttled")
        index = rcm.ResourceIndex("api")

        with self.assertRaises(rcm.ApiGatewayThrottledError):
            rcm.find_resource_by_path("api", "/chat", index)
        # A later lookup re-raises the remembered failure without listing again
        with self.assertRaises(rcm.ApiGatewayThrottledError):
            rcm.find_resource_by_path("api", "/a", index)

        self.assertEqual(self.list_mock.call_count, 1)


class HandlerTests(unittest.TestCase):
    """Reproduces the Dec 9 failure shape: several functions in one custom resource."""

    EVENT = {
        "RequestType": "Update",
        "StackId": "stack",
        "RequestId": "req",
        "LogicalResourceId": "ApiGatewayTimeoutConfig",
        "ResponseURL": "https://example.invalid",
        "ResourceProperties": {
            "ApiGatewayId": "api",
            "Functions": [
                {"name": "f1", "path": "/chat", "method": "POST"},
                {"name": "f2", "path": "/a", "method": "POST"},
                {"name": "f3", "path": "/assistant-api/execute-custom-auto", "method": "POST"},
            ],
        },
    }

    def setUp(self):
        rcm._api_gateway_cache.clear()
        env = mock.patch.dict(os.environ, {"API_GATEWAY_MAX_TIMEOUT_MS": "180000"})
        env.start()
        self.addCleanup(env.stop)
        apigw = mock.patch.object(rcm, "apigateway")
        self.apigw = apigw.start()
        self.addCleanup(apigw.stop)
        # Integrations already at target, so only resource lookup is exercised
        self.apigw.get_integration.return_value = {"timeoutInMillis": 180000}
        sleeper = mock.patch.object(rcm.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.context = mock.Mock(log_stream_name="stream")

    def run_handler(self):
        with mock.patch.object(rcm, "send_cfn_response") as send:
            rcm.handle_cloudformation_request(self.EVENT, self.context)
        return send.call_args[0][2], send.call_args[0][3]

    def test_three_functions_make_a_single_get_resources_call(self):
        paginator = make_paginator([[{"items": [
            {"id": "1", "path": "/chat"},
            {"id": "2", "path": "/a"},
            {"id": "3", "path": "/assistant-api/execute-custom-auto"},
        ]}]])
        self.apigw.get_paginator.return_value = paginator

        status, _ = self.run_handler()

        self.assertEqual(status, "SUCCESS")
        self.assertEqual(paginator.paginate.call_count, 1)

    def test_throttle_is_retried_and_deploy_succeeds(self):
        self.apigw.get_paginator.return_value = make_paginator([
            client_error(),
            [{"items": [
                {"id": "1", "path": "/chat"},
                {"id": "2", "path": "/a"},
                {"id": "3", "path": "/assistant-api/execute-custom-auto"},
            ]}],
        ])

        status, _ = self.run_handler()

        self.assertEqual(status, "SUCCESS")

    def test_persistent_throttle_fails_with_accurate_message(self):
        paginator = make_paginator([client_error() for _ in range(rcm.THROTTLE_MAX_ATTEMPTS)])
        self.apigw.get_paginator.return_value = paginator

        status, data = self.run_handler()

        self.assertEqual(status, "FAILED")
        messages = " ".join(r["message"] for r in data["Results"])
        self.assertIn("throttled", messages)
        self.assertNotIn("Resource not found", messages)
        # Listing is not re-attempted for each remaining function
        self.assertEqual(paginator.paginate.call_count, rcm.THROTTLE_MAX_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
