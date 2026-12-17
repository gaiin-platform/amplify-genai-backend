"""Helpers for building safe OData $filter / $search values for Microsoft Graph mail queries.

Shared by outlook.py and shared_inbox.py. Functions take an ``error_cls`` so each module
can raise its own error type for an invalid value.
"""
import re
from datetime import datetime
from typing import Optional

# A date or date-time as an LLM or user is likely to write it. Microsoft Graph only
# accepts yyyy-MM-ddTHH:mm:ss(.fff)?(Z|+HH:mm|-HH:mm) in an OData $filter, with a
# colon in the offset. Anything looser is normalized below.
_DATETIME_LITERAL = (
    r"(?P<date>\d{4}-\d{2}-\d{2})"
    r"(?:[Tt ](?P<hour>\d{2}):(?P<minute>\d{2})(?::(?P<second>\d{2})(?P<fraction>\.\d+)?)?)?"
    r"\s*(?P<tz>[Zz]|[+-]\d{2}(?::?\d{2})?)?"
)
_DATETIME_LITERAL_RE = re.compile(rf"^{_DATETIME_LITERAL}$")

# A date literal that is the right-hand side of an OData comparison, e.g.
# "receivedDateTime ge 2026-08-16T08:33:00-0500" or "... ge '2026-08-16'".
# eq/ne are left alone: they are almost always used on string properties, where a
# date-looking value must not be rewritten.
_FILTER_DATE_COMPARISON_RE = re.compile(
    rf"(?P<prefix>\b(?P<op>ge|gt|le|lt)\s+)(?P<quote>')?{_DATETIME_LITERAL}(?P=quote)?(?=\s|\)|$)",
    re.IGNORECASE,
)

# Which edge of a date-only value to use for each comparison operator, so that
# "ge 2026-08-16" means the start of that day and "le 2026-08-16" the end of it.
_DATE_ONLY_END_OPERATORS = {"gt", "le"}


def format_graph_datetime(match: "re.Match", is_end: bool, original: str, error_cls=ValueError) -> str:
    """Build a Graph-valid DateTimeOffset from a _DATETIME_LITERAL match.

    Raises error_cls if the value is not a real calendar date/time.
    """
    date_part = match.group("date")
    hour = match.group("hour")
    if hour is None:
        # Date only: cover the whole day.
        hour, minute, second = ("23", "59", "59") if is_end else ("00", "00", "00")
        fraction = ""
    else:
        minute = match.group("minute")
        second = match.group("second") or "00"
        fraction = match.group("fraction") or ""

    try:
        datetime(
            int(date_part[0:4]), int(date_part[5:7]), int(date_part[8:10]),
            int(hour), int(minute), int(second),
        )
    except ValueError:
        raise error_cls(
            f"Invalid date format: {original!r}. Use ISO 8601, e.g. '2024-01-01' or "
            "'2024-01-01T00:00:00Z'."
        )

    tz = match.group("tz")
    if not tz:
        tz = "Z"  # no timezone given: assume UTC
    elif tz in ("Z", "z"):
        tz = "Z"
    else:
        digits = tz[1:].replace(":", "")
        tz = f"{tz[0]}{digits[:2]}:{digits[2:] or '00'}"

    return f"{date_part}T{hour}:{minute}:{second}{fraction}{tz}"


def normalize_date_boundary(value: Optional[str], is_end: bool, error_cls=ValueError) -> Optional[str]:
    """
    Normalize a caller-supplied date/datetime string into a Graph-friendly ISO 8601
    string suitable for a receivedDateTime OData comparison.

    - None/empty input returns None.
    - Date-only input (no "T"), e.g. "2024-01-01", is expanded to cover the whole
      day: "T00:00:00Z" for the start boundary, "T23:59:59Z" for the end boundary.
    - Datetime input with no timezone designator gets "Z" appended (assume UTC).
    - Offsets are rewritten to the colon form Graph requires ("-0500" -> "-05:00",
      "-05" -> "-05:00"); missing seconds are filled in ("08:30" -> "08:30:00").
    - Anything that does not parse raises a clear error_cls instead of letting
      Microsoft Graph reject it with an opaque error later.
    """
    if not value:
        return None

    stripped = value.strip()
    if not stripped:
        return None

    match = _DATETIME_LITERAL_RE.match(stripped)
    if not match:
        raise error_cls(
            f"Invalid date format: {value!r}. Use ISO 8601, e.g. '2024-01-01' or "
            "'2024-01-01T00:00:00Z'."
        )
    return format_graph_datetime(match, is_end, value, error_cls)


def normalize_filter_query_dates(filter_query: str, error_cls=ValueError) -> str:
    """Rewrite date literals in a free-form OData $filter into Graph's required format.

    Only literals that are the right-hand side of a comparison (ge/gt/le/lt)
    are touched, so text inside quoted string values is left alone. Values already in
    the required format are returned unchanged.
    """

    def _rewrite(match: "re.Match") -> str:
        op = match.group("op").lower()
        literal = match.group(0)[len(match.group("prefix")):].strip("'")
        return match.group("prefix") + format_graph_datetime(
            match, op in _DATE_ONLY_END_OPERATORS, literal, error_cls
        )

    return _FILTER_DATE_COMPARISON_RE.sub(_rewrite, filter_query)


def escape_odata_string(value: str) -> str:
    """Escape a value for use inside a single-quoted OData string literal."""
    return value.replace("'", "''")
