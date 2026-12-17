"""HTTP session used for Microsoft Graph calls, with a default request timeout.

Graph calls made through a plain ``requests.Session`` have no timeout, so a slow
Graph response can outlast API Gateway's ~29 second integration limit when this
Lambda is called synchronously. The caller then gets a gateway 504 and this
Lambda reports its own failure afterwards, which produces two alerts for one
event. Bounding each request makes this Lambda fail first, with a single clear
error.

Timeouts are ``(connect, read)`` seconds. The read value is the time allowed
between bytes from the server, not a cap on the whole download. Both can be
overridden with the environment variables below.
"""
import os

import requests

DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 15


def _env_seconds(name, default):
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def default_timeout():
    return (
        _env_seconds("GRAPH_CONNECT_TIMEOUT_SECONDS", DEFAULT_CONNECT_TIMEOUT),
        _env_seconds("GRAPH_READ_TIMEOUT_SECONDS", DEFAULT_READ_TIMEOUT),
    )


class GraphSession(requests.Session):
    """requests.Session that applies a default timeout to every request.

    A ``timeout`` passed explicitly by the caller is left unchanged.
    """

    def request(self, method, url, **kwargs):
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = default_timeout()
        return super().request(method, url, **kwargs)
