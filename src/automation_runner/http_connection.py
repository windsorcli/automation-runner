"""HTTPS requests of a routine to its declared external hosts."""

import asyncio
import json as jsonlib
import logging
import math
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import httpx

from automation_runner.config import HttpAccess, HttpHost, is_public_host

DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 30.0
MAX_RESPONSE = 1024 * 1024
MAX_BODY = 256 * 1024
MAX_REDIRECTS = 3
MAX_IN_FLIGHT = 4
RATE = 1.0
BURST = 10
_MAX_CONNECT = 5.0
_MAX_HEADER_FILE = 8192
_REDIRECTS = (301, 302, 303, 307, 308)
# Caller headers that a redirect to another host keeps; it drops all others.
_PORTABLE = ("accept", "accept-language", "content-type", "user-agent")

logger = logging.getLogger("runtime")
# These libraries log each URL with its query string at INFO and DEBUG.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class HTTPError(Exception):
    """A request of the `http` connection failed."""


class Timeout(HTTPError):
    """The request took longer than its timeout."""


class ConnectionFailed(HTTPError):
    """DNS, TCP, or TLS failed, or the egress policy dropped the request."""


class ResponseTooLarge(HTTPError):
    """The response is larger than 1 MiB."""


class RateLimited(HTTPError):
    """The routine is above its request rate or its limit of requests in flight."""


class StatusError(HTTPError):
    """The response has a status of 400 or more, or a redirect broke the rules."""

    def __init__(self, message: str, status: int) -> None:
        """Take the message and the HTTP status."""
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Response:
    """A complete response, at most 1 MiB."""

    status: int
    headers: httpx.Headers
    content: bytes
    label: str = field(default="", repr=False, compare=False)

    @property
    def text(self) -> str:
        """The body as text, in the charset of the response or else UTF-8."""
        parsed = Message()
        parsed["content-type"] = self.headers.get("content-type", "")
        charset = parsed.get_content_charset()
        try:
            return self.content.decode(charset or "utf-8", errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        """Parse the body as JSON."""
        return jsonlib.loads(self.content)

    def raise_for_status(self) -> None:
        """Raise `StatusError` for a status of 400 or more."""
        if self.status >= 400:
            raise StatusError(f"{self.label} returned {self.status}", self.status)


def _seconds(timeout: float | timedelta) -> float:
    if isinstance(timeout, timedelta):
        seconds = timeout.total_seconds()
    elif isinstance(timeout, int | float) and not isinstance(timeout, bool):
        seconds = float(timeout)
    else:
        raise TypeError("timeout must be a number of seconds or a timedelta")
    if not math.isfinite(seconds) or not 0 < seconds <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be more than 0 and at most {MAX_TIMEOUT} seconds")
    return seconds


def _body(json: Any, content: str | bytes | None) -> bytes | None:
    if json is not None and content is not None:
        raise ValueError("give json or content, not both")
    body: bytes | None
    if json is not None:
        body = jsonlib.dumps(json, separators=(",", ":")).encode()
    elif isinstance(content, str):
        body = content.encode()
    elif isinstance(content, bytes) or content is None:
        body = content
    else:
        raise TypeError("content must be str or bytes")
    if body is not None and len(body) > MAX_BODY:
        raise ValueError(f"the request body is larger than {MAX_BODY} bytes")
    return body


def _port(url: httpx.URL) -> int:
    return url.port or (443 if url.scheme == "https" else 80)


def check_open_url(url: httpx.URL) -> None:
    """Raise `ValueError` for a URL that the open client cannot request."""
    if url.scheme != "https" or _port(url) != 443:
        raise ValueError("the open client only requests https URLs on port 443")
    if url.userinfo:
        raise ValueError("the URL must not have a user name or a password")
    if not is_public_host(url.host):
        raise ValueError(f"the open client cannot request the host {url.host!r}")


class Session:
    """The client, the limits, and the header Secrets of one routine."""

    def __init__(
        self,
        access: HttpAccess,
        secret_dir: Path,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Take the declared hosts and the directory of the header files."""
        self.access = access
        self.secret_dir = secret_dir
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self.in_flight = 0
        self._tokens = float(BURST)
        self._refilled = time.monotonic()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                verify=ssl.create_default_context(),
                trust_env=False,
                follow_redirects=False,
                limits=httpx.Limits(max_connections=MAX_IN_FLIGHT),
            )
        return self._client

    async def aclose(self) -> None:
        """Close the open connections."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _take(self) -> None:
        if self.in_flight >= MAX_IN_FLIGHT:
            raise RateLimited(f"a routine has at most {MAX_IN_FLIGHT} requests in flight")
        now = time.monotonic()
        self._tokens = min(float(BURST), self._tokens + (now - self._refilled) * RATE)
        self._refilled = now
        if self._tokens < 1:
            raise RateLimited(f"a routine makes at most {RATE:g} request a second")
        self._tokens -= 1

    def _secret_header(self, entry: HttpHost) -> tuple[str, str] | None:
        if entry.header is None:
            return None
        path = self.secret_dir / entry.host / "header"
        try:
            with path.open("rb") as file:
                raw = file.read(_MAX_HEADER_FILE + 1)
        except OSError:
            raise HTTPError(f"the header Secret of {entry.host} is not readable") from None
        value = raw.decode("latin-1").removesuffix("\n").removesuffix("\r")
        if len(raw) > _MAX_HEADER_FILE or not value or any(c in value for c in "\r\n\0"):
            raise HTTPError(f"the header Secret of {entry.host} is not a valid header value")
        return entry.header, value

    async def request(
        self,
        method: str,
        url: httpx.URL,
        entry: HttpHost | None,
        *,
        params: Mapping[str, Any] | None,
        json: Any,
        content: str | bytes | None,
        headers: Mapping[str, str] | None,
        timeout: float | timedelta,
    ) -> Response:
        """Send a request to a named host, or with no entry, to a URL of the open client."""
        seconds = _seconds(timeout)
        body = _body(json, content)
        extra = dict(headers or {})
        names = {name.lower() for name in extra}
        if "host" in names:
            raise ValueError("a request cannot set the Host header")
        secret = self._secret_header(entry) if entry else None
        if secret and secret[0].lower() in names:
            raise ValueError(f"the client of {entry.host} sets the {secret[0]} header")  # type: ignore[union-attr]
        if secret:
            extra[secret[0]] = secret[1]
        if params:
            url = url.copy_merge_params(dict(params))
        label = f"{method} {url.host}"
        self._take()
        self.in_flight += 1
        started = time.monotonic()
        outcome = "failed"
        try:
            response = await self._send(method, url, entry, body, extra, seconds, label)
            outcome = str(response.status)
            return response
        except HTTPError as error:
            outcome = type(error).__name__
            raise
        finally:
            self.in_flight -= 1
            logger.info("http %s %s in %.3f s", label, outcome, time.monotonic() - started)

    def _follow(self, response: httpx.Response, entry: HttpHost | None, label: str) -> httpx.URL:
        location = response.headers.get("location")
        if location is None:
            raise StatusError(f"{label} redirects with no Location", response.status_code)
        try:
            target = response.url.join(location)
            if entry is None:
                check_open_url(target)
            elif (target.scheme, target.host, _port(target)) != ("https", entry.host, entry.port):
                raise ValueError("another host")
        except (ValueError, httpx.InvalidURL):
            raise StatusError(
                f"{label} redirects to a host or a port that is not allowed",
                response.status_code,
            ) from None
        return target

    async def _send(
        self,
        method: str,
        url: httpx.URL,
        entry: HttpHost | None,
        body: bytes | None,
        headers: dict[str, str],
        seconds: float,
        label: str,
    ) -> Response:
        deadline = asyncio.get_running_loop().time() + seconds
        try:
            async with asyncio.timeout_at(deadline):
                for _ in range(MAX_REDIRECTS + 1):
                    left = max(0.01, deadline - asyncio.get_running_loop().time())
                    limits = httpx.Timeout(left, connect=min(_MAX_CONNECT, left / 2))
                    request = self._http().build_request(
                        method, url, content=body, headers=headers, timeout=limits
                    )
                    response = await self._http().send(request, stream=True)
                    try:
                        if response.status_code not in _REDIRECTS:
                            return await self._read(response, label)
                        target = self._follow(response, entry, label)
                    finally:
                        await response.aclose()
                    if response.status_code in (301, 302, 303) and method != "HEAD":
                        method, body = "GET", None
                    if target.host != url.host:
                        headers = {k: v for k, v in headers.items() if k.lower() in _PORTABLE}
                    url = target
                status = response.status_code
                raise StatusError(f"{label} redirects more than {MAX_REDIRECTS} times", status)
        except TimeoutError:
            raise Timeout(f"{label} took longer than {seconds:g} s") from None
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.NetworkError) as error:
            raise ConnectionFailed(f"{label} failed: {type(error).__name__}") from None
        except (httpx.RemoteProtocolError, httpx.ProxyError) as error:
            raise ConnectionFailed(f"{label} failed: {type(error).__name__}") from None
        except httpx.TimeoutException:
            raise Timeout(f"{label} took longer than {seconds:g} s") from None
        except httpx.HTTPError as error:
            raise HTTPError(f"{label} failed: {type(error).__name__}") from None

    @staticmethod
    async def _read(response: httpx.Response, label: str) -> Response:
        size = response.headers.get("content-length", "")
        if size.isdigit() and int(size) > MAX_RESPONSE:
            raise ResponseTooLarge(f"{label} returned more than {MAX_RESPONSE} bytes")
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > MAX_RESPONSE:
                raise ResponseTooLarge(f"{label} returned more than {MAX_RESPONSE} bytes")
            chunks.append(chunk)
        return Response(response.status_code, response.headers, b"".join(chunks), label)
