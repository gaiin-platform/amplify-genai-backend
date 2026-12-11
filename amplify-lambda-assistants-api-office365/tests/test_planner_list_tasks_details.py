"""
Unit tests for integrations.o365.planner.list_tasks_in_plan(include_details=True)
and get_task_details.

These tests mock the Microsoft Graph session, so they verify the requests we BUILD
and how we handle responses. The /details response shape is taken from the Graph
documentation, not from a live plan.

Run from the amplify-lambda-assistants-api-office365 directory:
    python -m unittest discover -s tests -v
"""
import json
import os
import sys
import types
import unittest
from unittest import mock

import requests

SERVICE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if SERVICE_ROOT not in sys.path:
    sys.path.insert(0, SERVICE_ROOT)


def _install_stubs():
    try:
        import pycommon.logger  # noqa: F401
    except ImportError:
        logger_mod = types.ModuleType("pycommon.logger")
        logger_mod.getLogger = lambda name: mock.MagicMock()
        sys.modules["pycommon"] = types.ModuleType("pycommon")
        sys.modules["pycommon.logger"] = logger_mod

    oauth_mod = types.ModuleType("integrations.oauth")
    oauth_mod.get_ms_graph_session = mock.MagicMock()
    sys.modules["integrations.oauth"] = oauth_mod


_install_stubs()
from integrations.o365 import planner  # noqa: E402

GRAPH = planner.GRAPH_ENDPOINT


def graph_response(status=200, body=None):
    resp = mock.MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    resp.json.return_value = body if body is not None else {}
    resp.text = json.dumps(body or {})
    # Mirror requests: raise_for_status raises on 4xx/5xx
    if not resp.ok:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{status} error")
    return resp


def task(task_id, title="T"):
    return {"id": task_id, "title": title, "@odata.etag": f'W/"etag-{task_id}"'}


DETAILS = {
    "@odata.context": "ctx",
    "@odata.etag": 'W/"details-etag"',
    "id": "T1",
    "description": "Write the report",
    "previewType": "checklist",
    "references": {},
    "checklist": {
        "g2": {"@odata.type": "#microsoft.graph.plannerChecklistItem",
               "title": "Second", "isChecked": True, "orderHint": "8586 b"},
        "g1": {"@odata.type": "#microsoft.graph.plannerChecklistItem",
               "title": "First", "isChecked": False, "orderHint": "8585 a"},
    },
}


class PlannerDetailsTestBase(unittest.TestCase):
    def setUp(self):
        self.session = mock.MagicMock()
        patcher = mock.patch.object(planner, "get_ms_graph_session", return_value=self.session)
        self.get_session = patcher.start()
        self.addCleanup(patcher.stop)

    def route(self, mapping):
        """session.get(url) -> response looked up by URL."""
        def _get(url, *a, **kw):
            return mapping[url]
        self.session.get.side_effect = _get


class ListTasksWithDetailsTests(PlannerDetailsTestBase):
    def test_details_included_for_each_task(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1"), task("T2")]}),
            f"{GRAPH}/planner/tasks/T1/details": graph_response(200, DETAILS),
            f"{GRAPH}/planner/tasks/T2/details": graph_response(200, {"description": "", "checklist": {}}),
        })
        result = planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")

        self.assertEqual([t["id"] for t in result], ["T1", "T2"])
        self.assertEqual(result[0]["description"], "Write the report")
        self.assertEqual(
            result[0]["checklist"],
            [{"id": "g1", "title": "First", "isChecked": False},
             {"id": "g2", "title": "Second", "isChecked": True}],
        )
        self.assertEqual(result[1]["checklist"], [])

    def test_access_token_is_passed_to_each_details_call(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1")]}),
            f"{GRAPH}/planner/tasks/T1/details": graph_response(200, DETAILS),
        })
        planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")
        for call in self.get_session.call_args_list:
            self.assertEqual(call.args, ("u", "microsoft_planner", "tok"))

    def test_no_odata_keys_and_task_etag_preserved(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1")]}),
            f"{GRAPH}/planner/tasks/T1/details": graph_response(200, DETAILS),
        })
        (result,) = planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")

        self.assertFalse([k for k in result if k.startswith("@odata")])
        for item in result["checklist"]:
            self.assertFalse([k for k in item if k.startswith("@odata")])
        # The task's etag (needed for updates/deletes) must not be replaced by the details etag
        self.assertEqual(result["etag"], 'W/"etag-T1"')
        self.assertEqual(result["id"], "T1")
        self.assertEqual(result["title"], "T")

    def test_task_deleted_mid_call_is_skipped_not_fatal(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1"), task("T2")]}),
            f"{GRAPH}/planner/tasks/T1/details": graph_response(404, {"error": {"message": "Not found"}}),
            f"{GRAPH}/planner/tasks/T2/details": graph_response(200, DETAILS),
        })
        result = planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")

        self.assertEqual([t["id"] for t in result], ["T1", "T2"])
        self.assertNotIn("description", result[0])  # kept without details
        self.assertEqual(result[1]["description"], "Write the report")

    def test_graph_error_is_surfaced_with_its_message_not_as_network_error(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1")]}),
            f"{GRAPH}/planner/tasks/T1/details": graph_response(
                403, {"error": {"code": "Forbidden", "message": "Access denied to plan"}}),
        })
        with self.assertRaises(planner.PlannerError) as ctx:
            planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")
        self.assertIn("Access denied to plan", str(ctx.exception))
        self.assertIn("403", str(ctx.exception))
        self.assertNotIn("Network error", str(ctx.exception))

    def test_real_network_error_still_reported_as_network_error(self):
        def _get(url, *a, **kw):
            if url.endswith("/tasks"):
                return graph_response(200, {"value": [task("T1")]})
            raise requests.ConnectionError("boom")
        self.session.get.side_effect = _get
        with self.assertRaises(planner.PlannerError) as ctx:
            planner.list_tasks_in_plan("u", "P1", include_details=True, access_token="tok")
        self.assertIn("Network error", str(ctx.exception))

    def test_include_details_false_makes_no_details_calls(self):
        self.route({
            f"{GRAPH}/planner/plans/P1/tasks": graph_response(200, {"value": [task("T1")]}),
        })
        result = planner.list_tasks_in_plan("u", "P1", access_token="tok")

        self.assertEqual(self.session.get.call_count, 1)
        self.assertEqual(result, [planner.format_task(task("T1"))])


class GetTaskDetailsTests(PlannerDetailsTestBase):
    def test_requests_details_endpoint_with_encoded_id(self):
        self.session.get.return_value = graph_response(200, DETAILS)
        planner.get_task_details("u", "a/b c", "tok")
        self.session.get.assert_called_once_with(f"{GRAPH}/planner/tasks/a%2Fb%20c/details")

    def test_missing_task_raises_task_not_found(self):
        self.session.get.return_value = graph_response(404, {"error": {"message": "x"}})
        with self.assertRaises(planner.TaskNotFoundError):
            planner.get_task_details("u", "T1", "tok")

    def test_access_token_is_optional(self):
        self.session.get.return_value = graph_response(200, DETAILS)
        planner.get_task_details("u", "T1")
        self.get_session.assert_called_once_with("u", "microsoft_planner", None)

    def test_null_description_and_checklist_are_handled(self):
        self.session.get.return_value = graph_response(200, {"description": None, "checklist": None})
        self.assertEqual(planner.get_task_details("u", "T1", "tok"),
                         {"description": "", "checklist": []})


if __name__ == "__main__":
    unittest.main()
