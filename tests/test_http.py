import asyncio
import dataclasses
import functools
import io
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx
import pytest

from automation_runner import http, logs, triggers
from automation_runner.config import Config, HttpAccess, HttpHost
from automation_runner.connection import Delivery
from automation_runner.http_connection import Session
from automation_runner.triggers import RegistrationError
from automation_runner.worker import Worker

API = HttpHost("api.example.com", 8443, "Authorization")
PLAIN = HttpHost("plain.example.com")
TOKEN = "Bearer s3cret-token"  # noqa: S105

Handler = Callable[[httpx.Request], Awaitable[httpx.Response] | httpx.Response]


def arun(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    @functools.wraps(test)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return wrapper


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"path": request.url.path})


def connect(
    tmp_path: Path, handler: Handler = ok, *, open_entry: bool = True
) -> tuple[Session, list[httpx.Request]]:
    """Give the current registry a session whose requests go to `handler`."""
    seen: list[httpx.Request] = []

    async def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result = handler(request)
        return await result if isinstance(result, Awaitable) else result

    (tmp_path / API.host).mkdir(exist_ok=True)
    (tmp_path / API.host / "header").write_text(TOKEN + "\n")
    session = Session(
        HttpAccess((API, PLAIN), open=open_entry), tmp_path, httpx.MockTransport(record)
    )
    triggers.current.http_session = session
    return session, seen


def test_client_needs_a_declared_host(tmp_path: Path) -> None:
    with pytest.raises(RegistrationError, match="no http connection"):
        http.client("api.example.com")
    connect(tmp_path, open_entry=False)
    assert isinstance(http.client("api.example.com"), http.Client)
    with pytest.raises(RegistrationError, match="not in connections.http"):
        http.client("other.example.com")
    with pytest.raises(RegistrationError, match='"\\*"'):
        http.client("*")
    triggers.current.imported = True
    with pytest.raises(RuntimeError, match="imported"):
        http.client("api.example.com")


@arun
async def test_a_module_function_needs_the_open_entry(tmp_path: Path) -> None:
    connect(tmp_path, open_entry=False)
    with pytest.raises(RegistrationError, match='"\\*"'):
        await http.get("https://hooks.example.org/")


@arun
async def test_a_named_client_sends_https_to_its_port_with_the_secret_header(
    tmp_path: Path,
) -> None:
    _, seen = connect(tmp_path)
    api = http.client("api.example.com")
    response = await api.post("/v1/items", params={"limit": 10}, json={"a": 1})
    assert response.status == 200
    assert response.json() == {"path": "/v1/items"}
    request = seen[0]
    assert str(request.url) == "https://api.example.com:8443/v1/items?limit=10"
    assert request.headers["authorization"] == TOKEN
    assert request.content == b'{"a":1}'
    (tmp_path / API.host / "header").write_text("Bearer new")
    await api.get("/")
    assert seen[1].headers["authorization"] == "Bearer new"
    await http.client("plain.example.com").get("/x")
    assert str(seen[2].url) == "https://plain.example.com/x"
    assert "authorization" not in seen[2].headers


@arun
async def test_the_code_cannot_set_the_secret_header_or_the_host(tmp_path: Path) -> None:
    connect(tmp_path)
    api = http.client("api.example.com")
    with pytest.raises(ValueError, match="Authorization"):
        await api.get("/", headers={"authorization": "Bearer mine"})
    with pytest.raises(ValueError, match="Host"):
        await api.get("/", headers={"Host": "other.example.com"})


@arun
async def test_a_missing_or_bad_secret_header_raises(tmp_path: Path) -> None:
    connect(tmp_path)
    api = http.client("api.example.com")
    (tmp_path / API.host / "header").write_text("a\r\nInjected: 1")
    with pytest.raises(http.HTTPError, match="not a valid header value") as caught:
        await api.get("/")
    assert "Injected" not in str(caught.value)
    (tmp_path / API.host / "header").unlink()
    with pytest.raises(http.HTTPError, match="not readable"):
        await api.get("/")


@pytest.mark.parametrize(
    "path", ["v1", "//other.example.com/x", "/a#b", "/a b", "/a\\b", "https://x.example.com/"]
)
@arun
async def test_a_named_client_takes_only_a_path(tmp_path: Path, path: str) -> None:
    connect(tmp_path)
    with pytest.raises(ValueError, match="path"):
        await http.client("api.example.com").get(path)


@arun
async def test_the_open_client_never_adds_a_secret_header(tmp_path: Path) -> None:
    _, seen = connect(tmp_path)
    web = http.client("*")
    await web.post("https://hooks.example.org/home", content="Door open")
    await http.get("https://api.example.com/v1/status")
    await http.put("https://api.example.com:443/v1/status", content=b"x")
    assert [str(request.url) for request in seen] == [
        "https://hooks.example.org/home",
        "https://api.example.com/v1/status",
        "https://api.example.com/v1/status",
    ]
    assert seen[0].content == b"Door open"
    assert all("authorization" not in request.headers for request in seen)


@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.example.org/",
        "https://hooks.example.org:8443/",
        "https://10.0.0.1/",
        "https://[::1]/",
        "https://localhost/",
        "https://printer.local/",
        "https://api.svc.cluster.local/",
        "https://user:pass@hooks.example.org/",
        "not a url",
    ],
)
@arun
async def test_the_open_client_refuses_a_url_that_breaks_the_rules(
    tmp_path: Path, url: str
) -> None:
    _, seen = connect(tmp_path)
    with pytest.raises(ValueError):
        await http.get(url)
    assert not seen


def redirects(*locations: str, status: int = 302) -> Handler:
    targets = iter(locations)

    def handler(request: httpx.Request) -> httpx.Response:
        target = next(targets, None)
        if target is None:
            return httpx.Response(200, text=f"{request.method} {request.content.decode()}")
        return httpx.Response(status, headers={"location": target})

    return handler


@arun
async def test_a_named_client_follows_redirects_on_its_host_and_port(tmp_path: Path) -> None:
    _, seen = connect(tmp_path, redirects("/b", "https://api.example.com:8443/c"))
    response = await http.client("api.example.com").post("/a", content="x")
    assert response.text == "GET "
    assert [request.url.path for request in seen] == ["/a", "/b", "/c"]
    assert all(request.headers["authorization"] == TOKEN for request in seen)


@arun
async def test_a_307_keeps_the_method_and_the_body(tmp_path: Path) -> None:
    connect(tmp_path, redirects("/b", status=307))
    response = await http.client("api.example.com").post("/a", content="x")
    assert response.text == "POST x"


@pytest.mark.parametrize(
    "location",
    ["https://other.example.com/", "https://api.example.com/", "http://api.example.com:8443/"],
)
@arun
async def test_a_named_client_refuses_a_redirect_to_another_host_or_port(
    tmp_path: Path, location: str
) -> None:
    _, seen = connect(tmp_path, redirects(location))
    with pytest.raises(http.StatusError, match="not allowed") as caught:
        await http.client("api.example.com").get("/a")
    assert caught.value.status == 302
    assert len(seen) == 1


@arun
async def test_a_client_follows_at_most_3_redirects(tmp_path: Path) -> None:
    _, seen = connect(tmp_path, redirects("/1", "/2", "/3", "/4"))
    with pytest.raises(http.StatusError, match="more than 3"):
        await http.client("api.example.com").get("/a")
    assert len(seen) == 4


@arun
async def test_the_open_client_follows_redirects_to_allowed_hosts_only(tmp_path: Path) -> None:
    _, seen = connect(tmp_path, redirects("https://cdn.example.net/x"))
    await http.get(
        "https://hooks.example.org/a",
        headers={"Authorization": "mine", "X-Api-Key": "key", "Accept": "text/plain"},
    )
    assert str(seen[1].url) == "https://cdn.example.net/x"
    assert "authorization" not in seen[1].headers
    assert "x-api-key" not in seen[1].headers
    assert seen[1].headers["accept"] == "text/plain"
    connect(tmp_path, redirects("https://192.168.1.1/"))
    with pytest.raises(http.StatusError):
        await http.get("https://hooks.example.org/a")


@arun
async def test_a_large_response_raises(tmp_path: Path) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(17):
            yield b"x" * 65536

    connect(tmp_path, lambda request: httpx.Response(200, content=chunks()))
    with pytest.raises(http.ResponseTooLarge):
        await http.get("https://hooks.example.org/")
    big = httpx.Response(200, headers={"content-length": str(2 * 1024 * 1024)}, content=b"")
    connect(tmp_path, lambda request: big)
    with pytest.raises(http.ResponseTooLarge):
        await http.get("https://hooks.example.org/")
    exact = httpx.Response(200, content=b"x" * 1024 * 1024)
    connect(tmp_path, lambda request: exact)
    assert len((await http.get("https://hooks.example.org/")).content) == 1024 * 1024


@arun
async def test_the_arguments_have_limits(tmp_path: Path) -> None:
    _, seen = connect(tmp_path)
    with pytest.raises(ValueError, match="body"):
        await http.post("https://hooks.example.org/", content=b"x" * (256 * 1024 + 1))
    with pytest.raises(ValueError, match="json or content"):
        await http.post("https://hooks.example.org/", json={}, content="x")
    with pytest.raises(ValueError, match="timeout"):
        await http.get("https://hooks.example.org/", timeout=31)
    with pytest.raises(ValueError, match="timeout"):
        await http.get("https://hooks.example.org/", timeout=0)
    with pytest.raises(TypeError):
        await http.get("https://hooks.example.org/", timeout="5")
    assert not seen


@arun
async def test_a_slow_response_raises_timeout(tmp_path: Path) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    connect(tmp_path, slow)
    with pytest.raises(http.Timeout):
        await http.get("https://hooks.example.org/?q=1", timeout=0.1)


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError],
)
@arun
async def test_a_failed_connection_raises_connection_failed(
    tmp_path: Path, error: type[httpx.TransportError]
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error(f"failed for {request.url}")

    connect(tmp_path, fail)
    with pytest.raises(http.ConnectionFailed) as caught:
        await http.get("https://hooks.example.org/a?token=x")
    assert "token" not in str(caught.value)
    assert caught.value.__cause__ is None


@arun
async def test_the_rate_has_a_burst_of_10(tmp_path: Path) -> None:
    _, seen = connect(tmp_path)
    for _ in range(10):
        await http.get("https://hooks.example.org/")
    with pytest.raises(http.RateLimited):
        await http.get("https://hooks.example.org/")
    assert len(seen) == 10


@arun
async def test_at_most_4_requests_are_in_flight(tmp_path: Path) -> None:
    release = asyncio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        await release.wait()
        return httpx.Response(204)

    session, seen = connect(tmp_path, held)
    tasks = [asyncio.create_task(http.get("https://hooks.example.org/")) for _ in range(4)]
    async with asyncio.timeout(5):
        while len(seen) < 4:
            await asyncio.sleep(0.01)
    with pytest.raises(http.RateLimited, match="in flight"):
        await http.get("https://hooks.example.org/")
    release.set()
    assert [response.status for response in await asyncio.gather(*tasks)] == [204] * 4
    assert session.in_flight == 0
    await session.aclose()


@arun
async def test_each_request_is_logged_with_no_path_query_header_or_body(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    connect(tmp_path, lambda request: httpx.Response(201, text="reply-body"))
    with caplog.at_level(logging.DEBUG):
        await http.client("api.example.com").post(
            "/v1/path-value?key=query-value", params={"p": "param-value"}, content="request-body"
        )
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "http POST api.example.com 201 in" in text
    hidden = ("path-value", "query-value", "param-value", "request-body", "reply-body", "s3cret")
    for secret in hidden:
        assert secret not in text


def test_the_http_libraries_stay_quiet_at_debug() -> None:
    logs.configure("hall-lights", "DEBUG", io.StringIO())
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() == logging.WARNING


def test_a_response_decodes_its_text_and_checks_its_status() -> None:
    latin = http.Response(
        200, httpx.Headers({"content-type": "text/plain; charset=latin-1"}), b"\xe9"
    )
    assert latin.text == "é"
    assert http.Response(200, httpx.Headers(), "é".encode()).text == "é"
    unknown = httpx.Headers({"content-type": "text/plain; charset=nope"})
    assert http.Response(200, unknown, b"a").text == "a"
    http.Response(399, httpx.Headers(), b"").raise_for_status()
    with pytest.raises(http.StatusError) as caught:
        http.Response(404, httpx.Headers(), b"", "GET api.example.com/x").raise_for_status()
    assert caught.value.status == 404
    assert str(caught.value) == "GET api.example.com/x returned 404"


async def until(condition: Callable[[], object], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.01)


CODE = """
from pathlib import Path

from automation_runner import http, mqtt

TRACE = Path(__file__).parent.parent / "trace"
api = http.client("api.example.com")


def note(text):
    with TRACE.open("a") as file:
        file.write(text + "\\n")


async def setup():
    note(f"setup:{(await api.get('/setup')).status}")


@mqtt.on("sensors/slow")
async def slow(message):
    note("slow:start")
    try:
        response = await api.get("/slow")
        note(f"slow:end:{response.status}")
    except Exception as error:
        note(f"slow:{type(error).__name__}")
        raise


@mqtt.on("sensors/fast")
async def fast(message):
    note("fast")
"""


def run_worker(
    config: Config,
    tmp_path: Path,
    handler: Callable[[httpx.Request], Coroutine[None, None, httpx.Response]],
    script: Callable[[Worker, Callable[[str], None]], Awaitable[None]],
) -> list[str]:
    (config.code_dir / f"{config.routine}.py").write_text(CODE)
    (tmp_path / "http" / API.host).mkdir(parents=True)
    (tmp_path / "http" / API.host / "header").write_text(TOKEN)
    config = dataclasses.replace(config, http=HttpAccess((API,)), http_secret_dir=tmp_path / "http")

    async def run() -> None:
        worker = Worker(config, "hash")
        assert worker.http is not None
        worker.http._transport = httpx.MockTransport(handler)
        connection = worker.connection
        assert connection
        connection.ack = lambda delivery: None  # type: ignore[method-assign]
        connection.connected.set()
        connection.run = connection._closing.wait  # type: ignore[assignment,method-assign]
        task = asyncio.create_task(worker.run())
        await until(lambda: worker.started)
        mids = iter(range(1, 1000))

        def send(topic: str) -> None:
            worker._deliver(Delivery(topic, b"1", connection.session, 1, next(mids)))

        await script(worker, send)
        worker.stop()
        async with asyncio.timeout(5):
            await task

    asyncio.run(run())
    path = config.code_dir.parent / "trace"
    return path.read_text().split() if path.exists() else []


def test_a_request_is_a_wait_that_lets_other_handlers_run(config: Config, tmp_path: Path) -> None:
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/slow":
            await release.wait()
        return httpx.Response(200)

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/slow")
        send("sensors/fast")
        trace = config.code_dir.parent / "trace"
        await until(lambda: "fast" in trace.read_text())
        release.set()
        await until(lambda: "slow:end" in trace.read_text())

    lines = run_worker(config, tmp_path, handler, script)
    assert lines == ["setup:200", "slow:start", "fast", "slow:end:200"]


def test_disable_ends_a_request_with_routine_disabled(config: Config, tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/slow":
            await asyncio.sleep(60)
        return httpx.Response(200)

    async def script(worker: Worker, send: Callable[[str], None]) -> None:
        send("sensors/slow")
        await until(lambda: worker.steps.waiters)
        worker.disable()
        trace = config.code_dir.parent / "trace"
        await until(lambda: "slow:RoutineDisabled" in trace.read_text())
        assert worker.http is not None
        await until(lambda: worker.http is not None and worker.http.in_flight == 0)

    lines = run_worker(config, tmp_path, handler, script)
    assert lines == ["setup:200", "slow:start", "slow:RoutineDisabled"]


def test_the_package_exports_http() -> None:
    import automation_runner

    assert automation_runner.http is http
    assert "http" in automation_runner.__all__
