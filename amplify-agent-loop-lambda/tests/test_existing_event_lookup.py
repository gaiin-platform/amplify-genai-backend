"""
Contract test: the email scheduler's existing-event lookup (Step 2.55) must read the
events the Office 365 connector really returns.

The connector formats events with `format_event`, which flattens `start`, `end` and
`location` to plain strings. This test loads the real `format_event` (not a copy of its
output) and feeds the result to `build_existing_event`.

Run from the amplify-agent-loop-lambda directory:
    python -m pytest tests/test_existing_event_lookup.py -q
"""
import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

AGENT_LOOP_ROOT = Path(__file__).resolve().parents[1]
CALENDAR_PATH = (
    AGENT_LOOP_ROOT.parent
    / "amplify-lambda-assistants-api-office365"
    / "integrations"
    / "o365"
    / "calendar.py"
)

from events.calendar_event_shape import build_existing_event  # noqa: E402


@pytest.fixture
def connector_calendar(monkeypatch):
    """Load the connector's calendar.py with its AWS/OAuth dependencies stubbed."""
    monkeypatch.setitem(sys.modules, "pycommon.logger", SimpleNamespace(getLogger=logging.getLogger))
    if "pycommon" not in sys.modules:
        monkeypatch.setitem(sys.modules, "pycommon", ModuleType("pycommon"))

    integrations = ModuleType("integrations")
    oauth = SimpleNamespace(get_ms_graph_session=lambda *a, **k: None)
    admin = SimpleNamespace(
        get_default_timezone_windows=lambda: "Central Standard Time",
        get_default_timezone_iana=lambda: "America/Chicago",
    )
    o365 = ModuleType("integrations.o365")
    monkeypatch.setitem(sys.modules, "integrations", integrations)
    monkeypatch.setitem(sys.modules, "integrations.oauth", oauth)
    monkeypatch.setitem(sys.modules, "integrations.o365", o365)
    monkeypatch.setitem(sys.modules, "integrations.o365.admin_config", admin)

    spec = importlib.util.spec_from_file_location("connector_calendar", CALENDAR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RAW_GRAPH_EVENT = {
    "id": "AAMk-event-1",
    "subject": "Quarterly sync",
    "start": {"dateTime": "2026-12-14T15:00:00.0000000", "timeZone": "Central Standard Time"},
    "end": {"dateTime": "2026-12-14T16:00:00.0000000", "timeZone": "Central Standard Time"},
    "location": {"displayName": "Room 4B"},
    "organizer": {"emailAddress": {"name": "Pat Lee"}},
}


def test_reads_real_connector_output_with_prefer_timezone(connector_calendar):
    formatted = connector_calendar.format_event(RAW_GRAPH_EVENT, times_already_local=True)
    # Pin the connector contract this consumer depends on
    assert isinstance(formatted["start"], str)
    assert isinstance(formatted["end"], str)
    assert isinstance(formatted["location"], str)

    assert build_existing_event(formatted) == {
        "event_id": "AAMk-event-1",
        "subject": "Quarterly sync",
        "start": "2026-12-14T15:00:00.0000000",
        "end": "2026-12-14T16:00:00.0000000",
        "location": "Room 4B",
    }


def test_reads_real_connector_output_with_utc_conversion(connector_calendar):
    raw = dict(RAW_GRAPH_EVENT)
    raw["start"] = {"dateTime": "2026-12-14T21:00:00.0000000", "timeZone": "UTC"}
    raw["end"] = {"dateTime": "2026-12-14T22:00:00.0000000", "timeZone": "UTC"}
    formatted = connector_calendar.format_event(raw, times_already_local=False)

    event = build_existing_event(formatted)
    assert event["event_id"] == "AAMk-event-1"
    assert event["subject"] == "Quarterly sync"
    assert event["start"] == formatted["start"] and event["start"].startswith("2026-12-14T15:00:00")
    assert event["end"] == formatted["end"] and event["end"].startswith("2026-12-14T16:00:00")
    assert event["location"] == "Room 4B"


def test_event_without_location_gives_empty_string(connector_calendar):
    raw = {k: v for k, v in RAW_GRAPH_EVENT.items() if k != "location"}
    event = build_existing_event(connector_calendar.format_event(raw, times_already_local=True))
    assert event["location"] == ""
    assert event["event_id"] == "AAMk-event-1"


def test_still_accepts_raw_graph_shape():
    event = build_existing_event(RAW_GRAPH_EVENT)
    assert event == {
        "event_id": "AAMk-event-1",
        "subject": "Quarterly sync",
        "start": "2026-12-14T15:00:00.0000000",
        "end": "2026-12-14T16:00:00.0000000",
        "location": "Room 4B",
    }


def test_legacy_alias_fields():
    event = build_existing_event(
        {"event_id": "E9", "title": "Standup", "start_time": "2026-12-14T09:00", "end_time": "2026-12-14T09:15"}
    )
    assert event == {
        "event_id": "E9",
        "subject": "Standup",
        "start": "2026-12-14T09:00",
        "end": "2026-12-14T09:15",
        "location": "",
    }


@pytest.mark.parametrize("bad", [None, 5, [], {}])
def test_unexpected_value_types_do_not_raise(bad):
    event = build_existing_event({"id": "E1", "start": bad, "end": bad, "location": bad})
    assert event["event_id"] == "E1"
    assert event["start"] == "" and event["end"] == "" and event["location"] == ""
