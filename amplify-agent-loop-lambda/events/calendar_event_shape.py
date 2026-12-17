"""
Helpers for reading calendar events returned by the Office 365 connector.

The connector's `get_events_between_dates` returns events already flattened by
`format_event` (amplify-lambda-assistants-api-office365/integrations/o365/calendar.py):
`start`, `end` and `location` are plain strings. Raw Microsoft Graph events carry
`start: {dateTime, timeZone}` and `location: {displayName}` instead. Both shapes are
accepted here so the consumer keeps working if either side changes.

This module has no third-party imports so it can be unit tested on its own.
"""
from typing import Any, Dict


def _text(value: Any, nested_key: str) -> str:
    """Return a plain string from either a string or a Graph object like {nested_key: ...}."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        nested = value.get(nested_key)
        return nested if isinstance(nested, str) else ''
    return ''


def build_existing_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """
    Reduce a connector (or raw Graph) calendar event to the fields the scheduler carries
    forward for reschedule/cancel requests: event_id, subject, start, end, location.
    """
    return {
        'event_id': event.get('id') or event.get('event_id'),
        'subject': event.get('subject') or event.get('title', ''),
        'start': _text(event.get('start'), 'dateTime') or event.get('start_time', ''),
        'end': _text(event.get('end'), 'dateTime') or event.get('end_time', ''),
        'location': _text(event.get('location'), 'displayName'),
    }
