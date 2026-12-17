"""Validation for the admin-configured documentation link."""

import re
from urllib.parse import urlsplit


DOCUMENTATION_URL_ERROR = "Enter an absolute HTTPS URL without credentials, or leave it blank."

# Check the original authority before parsing so a missing host, empty userinfo,
# or a backslash cannot be silently reinterpreted as part of a valid URL.
_ABSOLUTE_HTTPS_URL = re.compile(
    r'https://(?:\[[0-9a-f:.]+\]|[^/?#@:\[\]\\\s%<>{}|^"]+)'
    r'(?::[0-9]+)?(?:[/?#][^\\\s]*)?',
    re.IGNORECASE,
)
_INVALID_URL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def normalize_documentation_url(value: object) -> str | None:
    """Trim a valid URL or a cleared setting. Return None for invalid values."""
    if not isinstance(value, str):
        return None

    url = value.strip()
    if not url:
        return ""

    if not _ABSOLUTE_HTTPS_URL.fullmatch(url) or _INVALID_URL_CHARACTERS.search(url):
        return None

    try:
        parsed = urlsplit(url)
        _ = parsed.port  # Accessing the port rejects out-of-range values.
    except ValueError:
        return None

    return url if parsed.hostname else None


def update_documentation_url(value, persist):
    """Validate the setting before allowing it to be written."""
    url = normalize_documentation_url(value)
    if url is None:
        return {"success": False, "message": DOCUMENTATION_URL_ERROR}
    return persist(url)
