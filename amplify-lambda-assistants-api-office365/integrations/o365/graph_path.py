"""Helpers for building Microsoft Graph request paths."""
from urllib.parse import quote


def encode_path_id(value):
    """Percent-encode an opaque Graph id so it is safe as a single URL path segment.

    Graph message and attachment ids are base64url-like and can contain "+", "/" and
    "=". Left as is, a "/" adds path segments and "+" or "=" can be misread, which
    Graph answers with ErrorInvalidIdMalformed.
    """
    return quote(str(value), safe="")
