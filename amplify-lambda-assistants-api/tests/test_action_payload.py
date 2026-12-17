import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from service.action_payload import ActionPayloadError, validate_action_payload


OP = {
    "parameters": {
        "type": "object",
        "required": ["count", "date"],
        "properties": {
            "count": {"type": "integer", "minimum": 1, "maximum": 10},
            "date": {"type": "string", "format": "date"},
            "time": {"type": "string", "format": "date-time"},
            "order": {"enum": ["asc", "desc"]},
            "fraction": {"type": "number", "multipleOf": 0.1},
            "emails": {"type": "array", "items": {"type": "string", "format": "email"}},
        },
    }
}
BASE = {"count": 6, "date": "2024-02-29"}


def test_valid_action_payload():
    validate_action_payload(
        {
            **BASE,
            "time": "2024-02-29T09:00:00-06:00",
            "order": "desc",
            "fraction": 0.3,
            "emails": ["sample@example.com"],
        },
        OP,
    )


@pytest.mark.parametrize(
    ("patch", "message"),
    [
        ({"count": 11}, "count must be at most 10"),
        ({"count": 0}, "count must be at least 1"),
        ({"count": "6"}, "count must be of type integer"),
        ({"date": "2026-02-29"}, "date must use date format"),
        ({"time": "2024-02-29T09:00:00"}, "time must use date-time format"),
        ({"time": "2024-04-31T09:00:00Z"}, "time must use date-time format"),
        ({"order": "sideways"}, "order must be one of"),
        ({"fraction": 0.31}, "fraction must be a multiple of"),
        ({"emails": ["sample@example.com", "broken@"]}, r"emails\[1\] must use email format"),
    ],
)
def test_invalid_action_payload_names_the_field(patch, message):
    with pytest.raises(ActionPayloadError, match=message):
        validate_action_payload({**BASE, **patch}, OP)


def test_missing_required_parameter():
    with pytest.raises(ActionPayloadError, match="missing required parameter 'date'"):
        validate_action_payload({"count": 2}, OP)
