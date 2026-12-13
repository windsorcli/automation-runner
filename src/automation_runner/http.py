"""The `http` connection of a routine: HTTPS requests to declared external hosts."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import httpx

from automation_runner import triggers, waits
from automation_runner.config import HttpHost
from automation_runner.http_connection import (
    DEFAULT_TIMEOUT,
    ConnectionFailed,
    HTTPError,
    RateLimited,
    Response,
    ResponseTooLarge,
    Session,
    StatusError,
    Timeout,
    check_open_url,
)
from automation_runner.triggers import RegistrationError

Params = Mapping[str, Any] | None
Headers = Mapping[str, str] | None
Body = str | bytes | None


def _session() -> Session:
    session: Session | None = triggers.current.http_session
    if session is None:
        raise RegistrationError("the routine has no http connection")
    return session


def _open_session() -> Session:
    session = _session()
    if not session.access.open:
        raise RegistrationError('the routine has no "*" entry in connections.http')
    return session


def _path_url(entry: HttpHost, path: str) -> httpx.URL:
    if not isinstance(path, str):
        raise TypeError("path must be a string")
    if not path.startswith("/") or path.startswith("//") or "#" in path:
        raise ValueError("path must start with one / and have no fragment")
    if any(character.isspace() or character == "\\" for character in path):
        raise ValueError("path must not have white space or a backslash")
    port = "" if entry.port == 443 else f":{entry.port}"
    url = httpx.URL(f"https://{entry.host}{port}{path}")
    if url.host != entry.host or (url.port or 443) != entry.port:
        raise ValueError(f"path changes the host or the port of {entry.host}")
    return url


def _open_url(target: str) -> httpx.URL:
    if not isinstance(target, str):
        raise TypeError("url must be a string")
    try:
        url = httpx.URL(target)
    except httpx.InvalidURL:
        raise ValueError("url is not a valid URL") from None
    check_open_url(url)
    return url


class Client:
    """The client of one named host; each method takes a path."""

    def __init__(self, entry: HttpHost) -> None:
        """Take the declared host; `client` makes it."""
        self.host = entry.host
        self._entry = entry

    def __repr__(self) -> str:
        """Show the host."""
        return f"http.client({self.host!r})"

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Params = None,
        json: Any = None,
        content: Body = None,
        headers: Headers = None,
        timeout: float | timedelta = DEFAULT_TIMEOUT,
    ) -> Response:
        """Send a request to `path` on the host, and return the complete response."""
        url = _path_url(self._entry, path)
        call = _session().request(
            method,
            url,
            self._entry,
            params=params,
            json=json,
            content=content,
            headers=headers,
            timeout=timeout,
        )
        return await waits.as_wait(call)

    async def get(self, path: str, **options: Any) -> Response:
        """Send a GET request."""
        return await self.request("GET", path, **options)

    async def post(self, path: str, **options: Any) -> Response:
        """Send a POST request."""
        return await self.request("POST", path, **options)

    async def put(self, path: str, **options: Any) -> Response:
        """Send a PUT request."""
        return await self.request("PUT", path, **options)

    async def patch(self, path: str, **options: Any) -> Response:
        """Send a PATCH request."""
        return await self.request("PATCH", path, **options)

    async def delete(self, path: str, **options: Any) -> Response:
        """Send a DELETE request."""
        return await self.request("DELETE", path, **options)


class OpenClient:
    """The client of the `"*"` entry; each method takes a full https URL on port 443."""

    def __repr__(self) -> str:
        """Show the entry."""
        return "http.client('*')"

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: Params = None,
        json: Any = None,
        content: Body = None,
        headers: Headers = None,
        timeout: float | timedelta = DEFAULT_TIMEOUT,
    ) -> Response:
        """Send a request to `url`, and return the complete response."""
        target = _open_url(url)
        call = _open_session().request(
            method,
            target,
            None,
            params=params,
            json=json,
            content=content,
            headers=headers,
            timeout=timeout,
        )
        return await waits.as_wait(call)

    async def get(self, url: str, **options: Any) -> Response:
        """Send a GET request."""
        return await self.request("GET", url, **options)

    async def post(self, url: str, **options: Any) -> Response:
        """Send a POST request."""
        return await self.request("POST", url, **options)

    async def put(self, url: str, **options: Any) -> Response:
        """Send a PUT request."""
        return await self.request("PUT", url, **options)

    async def patch(self, url: str, **options: Any) -> Response:
        """Send a PATCH request."""
        return await self.request("PATCH", url, **options)

    async def delete(self, url: str, **options: Any) -> Response:
        """Send a DELETE request."""
        return await self.request("DELETE", url, **options)


_open = OpenClient()


def client(host: str) -> Client | OpenClient:
    """Return the client of a host in `connections.http`, or with `"*"`, the open client.

    Call it when the routine is imported. A host that is not declared raises
    `RegistrationError`.
    """
    if triggers.current.imported:
        raise RuntimeError("get http clients when the routine is imported")
    if host == "*":
        _open_session()
        return _open
    entry = _session().access.named(host)
    if entry is None:
        raise RegistrationError(f"{host!r} is not in connections.http")
    return Client(entry)


async def get(url: str, **options: Any) -> Response:
    """Send a GET request with the open client."""
    return await _open.request("GET", url, **options)


async def post(url: str, **options: Any) -> Response:
    """Send a POST request with the open client."""
    return await _open.request("POST", url, **options)


async def put(url: str, **options: Any) -> Response:
    """Send a PUT request with the open client."""
    return await _open.request("PUT", url, **options)


async def patch(url: str, **options: Any) -> Response:
    """Send a PATCH request with the open client."""
    return await _open.request("PATCH", url, **options)


async def delete(url: str, **options: Any) -> Response:
    """Send a DELETE request with the open client."""
    return await _open.request("DELETE", url, **options)


__all__ = [
    "Client",
    "ConnectionFailed",
    "HTTPError",
    "OpenClient",
    "RateLimited",
    "Response",
    "ResponseTooLarge",
    "StatusError",
    "Timeout",
    "client",
    "delete",
    "get",
    "patch",
    "post",
    "put",
]
